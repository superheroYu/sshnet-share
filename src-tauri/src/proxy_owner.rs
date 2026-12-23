//! Bind authorization to a particular listener for the lifetime of an SSH
//! connection. A server can reopen the same port without even changing PID.
use super::*;
use std::io;
use tokio::net::TcpStream as AsyncStream;

const OWNER_CHANGED: &str = "本地代理监听发生变化，已阻止共享，请等待重新验证。";
const OWNER_UNKNOWN: &str = "无法确认本地代理监听进程，已阻止共享。";
const OWNER_AMBIGUOUS: &str = "同一端口存在多个本地监听，无法安全确认代理，请检查端口绑定。";
const REPLACED: &str = "本地代理已更换，已阻止新连接。请核实代理后重新启动隧道。";
pub(super) const PROXY_RECONFIRM: &str =
    "本地代理已更换，已暂停自动恢复。请核实代理后手动启动隧道。";
const OVERLOAD: &str = "标准隧道已达 256 条并发连接上限，已拒绝新连接。";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct ListenerId {
    pid: u32,
    created: i64,
}

#[cfg(windows)]
fn listener(port: u16) -> io::Result<ListenerId> {
    use std::mem::{offset_of, size_of};
    use windows_sys::Win32::{
        Foundation::{ERROR_INSUFFICIENT_BUFFER, NO_ERROR},
        NetworkManagement::IpHelper::{
            GetExtendedTcpTable, MIB_TCP6ROW_OWNER_MODULE, MIB_TCP6TABLE_OWNER_MODULE,
            MIB_TCPROW_OWNER_MODULE, MIB_TCPTABLE_OWNER_MODULE, TCP_TABLE_OWNER_MODULE_LISTENER,
        },
        Networking::WinSock::{AF_INET, AF_INET6},
    };

    // Request only listening sockets. Module tables expose the listener's
    // creation time directly. No process handles or elevated rights are used.
    fn table(family: u16) -> io::Result<Vec<u64>> {
        let mut data = vec![0u64; 4096];
        for _ in 0..4 {
            let mut bytes = (data.len() * size_of::<u64>()) as u32;
            // SAFETY: data is writable, aligned for the Windows table, and
            // the API receives its capacity in bytes. It retains no pointer.
            let status = unsafe {
                GetExtendedTcpTable(
                    data.as_mut_ptr().cast(),
                    &mut bytes,
                    0,
                    family.into(),
                    TCP_TABLE_OWNER_MODULE_LISTENER,
                    0,
                )
            };
            match status {
                NO_ERROR => return Ok(data),
                ERROR_INSUFFICIENT_BUFFER if bytes <= 16 * 1024 * 1024 => {
                    data.resize((bytes as usize).div_ceil(size_of::<u64>()), 0);
                }
                code => return Err(io::Error::from_raw_os_error(code as i32)),
            }
        }
        Err(ErrorKind::WouldBlock.into())
    }

    // The first table member is a DWORD count. Both variable-length tables
    // can have padding before the first row, so use the generated ABI offsets.
    macro_rules! rows {
        ($data:expr, $header:ty, $row:ty) => {{
            let offset = offset_of!($header, table);
            let count = $data[0] as u32 as usize;
            if count > ($data.len() * size_of::<u64>() - offset) / size_of::<$row>() {
                return Err(ErrorKind::InvalidData.into());
            }
            // SAFETY: bounds checked above, aligned u64 storage, and the
            // matching Windows POD rows contain only integers and arrays.
            unsafe {
                std::slice::from_raw_parts(
                    $data.as_ptr().cast::<u8>().add(offset).cast::<$row>(),
                    count,
                )
            }
        }};
    }

    let network_port = port.to_be();
    let ip = std::net::Ipv4Addr::LOCALHOST.octets();
    let v4 = table(AF_INET)?;
    let rows = rows!(v4, MIB_TCPTABLE_OWNER_MODULE, MIB_TCPROW_OWNER_MODULE);
    if let Some(id) = unique(
        rows.iter()
            .filter(|r| {
                r.dwLocalPort as u16 == network_port
                    && (r.dwLocalAddr == 0 || r.dwLocalAddr.to_ne_bytes() == ip)
            })
            .map(|r| ListenerId {
                pid: r.dwOwningPid,
                created: r.liCreateTimestamp,
            }),
    )? {
        return Ok(id);
    }

    // A dual-stack IPv6 wildcard listener may also accept IPv4 loopback.
    let v6 = table(AF_INET6)?;
    let rows = rows!(v6, MIB_TCP6TABLE_OWNER_MODULE, MIB_TCP6ROW_OWNER_MODULE);
    let mapped = std::net::Ipv4Addr::LOCALHOST.to_ipv6_mapped().octets();
    unique(
        rows.iter()
            .filter(|r| {
                r.dwLocalPort as u16 == network_port
                    && (r.ucLocalAddr == [0; 16] || r.ucLocalAddr == mapped)
            })
            .map(|r| ListenerId {
                pid: r.dwOwningPid,
                created: r.liCreateTimestamp,
            }),
    )?
    .ok_or_else(|| ErrorKind::NotFound.into())
}

// With overlapping wildcard and explicit bindings, choosing a preferred
// row in this table cannot force the kernel to route TCP to that listener.
#[cfg(any(windows, test))]
fn unique(mut owners: impl Iterator<Item = ListenerId>) -> io::Result<Option<ListenerId>> {
    let first = owners.next();
    if owners.next().is_some() {
        return Err(ErrorKind::AddrInUse.into());
    }
    if first.is_some_and(|id| id.pid == 0 || id.created == 0) {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok(first)
}

#[cfg(not(windows))]
fn listener(_port: u16) -> io::Result<ListenerId> {
    Err(ErrorKind::Unsupported.into())
}

#[derive(Clone)]
pub(super) struct ProxyOwner(Arc<Owner>);

struct Owner {
    notify_replacement: Box<dyn Fn(&str) + Send + Sync>,
    gate_recovery: Option<Box<dyn Fn(bool) + Send + Sync>>,
    notify_overload: Box<dyn Fn() + Send + Sync>,
    strict: Profile,
    current: Mutex<Verified>,
    // Bound blocking lookups even if every connecting stream is cancelled.
    slots: Arc<tokio::sync::Semaphore>,
}

struct Verified {
    listener: ListenerId,
    rejected_at: Option<Instant>,
    manual_only: bool,
}

fn needs_fresh_challenge(pin: Option<ListenerId>, listener: ListenerId) -> bool {
    pin.is_some_and(|approved| approved != listener)
}

pub(super) fn clear_listener_pin(manager: &TunnelManager, id: &str) -> Result<(), String> {
    manager
        .proxy_listener_pins
        .lock()
        .map_err(|_| OWNER_UNKNOWN.to_string())?
        .remove(id);
    Ok(())
}

impl ProxyOwner {
    pub(super) fn verify(
        app: &AppHandle,
        profile: &Profile,
        generation: u64,
    ) -> Result<Self, (StartFailureKind, String)> {
        // validate_configured_proxy relies on this for the profile used here.
        check_proxy_scope(profile).map_err(|s| (StartFailureKind::Permanent, s))?;
        let manager = app.state::<TunnelManager>();
        let pin = if profile.allow_unverified_proxy {
            manager
                .proxy_listener_pins
                .lock()
                .map_err(|_| (StartFailureKind::Permanent, OWNER_UNKNOWN.to_string()))?
                .get(&profile.id)
                .copied()
        } else {
            None
        };
        // An absent or ambiguous listener never becomes an approval. Keep
        // the pin while waiting so a later owner must still prove forwarding.
        let original = listener(profile.local_proxy_port).map_err(|e| {
            let reason = match e.kind() {
                ErrorKind::AddrInUse => OWNER_AMBIGUOUS,
                ErrorKind::NotFound => {
                    "无法连接指定的本地代理端口，请检查代理是否已启动，并核对端口。"
                }
                _ => OWNER_UNKNOWN,
            };
            (StartFailureKind::ProxyRetry, reason.to_string())
        })?;
        let mut strict = profile.clone();
        strict.allow_unverified_proxy = false;
        strict.unverified_proxy_scope = None;
        if needs_fresh_challenge(pin, original) {
            // Revoke the old restart intent before probing. No application
            // mutex is held during the network operation.
            gate_proxy_recovery(app, profile, generation, true);
            if validate_configured_proxy(&strict).is_err()
                || listener(profile.local_proxy_port).ok() != Some(original)
            {
                return Err((StartFailureKind::Permanent, PROXY_RECONFIRM.into()));
            }
            gate_proxy_recovery(app, profile, generation, false);
        } else {
            validate_configured_proxy(profile)?;
            if listener(profile.local_proxy_port).ok() != Some(original) {
                return Err((StartFailureKind::ProxyRetry, OWNER_CHANGED.into()));
            }
        }
        if profile.allow_unverified_proxy {
            let invalid = || (StartFailureKind::Permanent, PROXY_RECONFIRM.to_string());
            let _guard = manager.lifecycle.lock().map_err(|_| invalid())?;
            if reconnect_generation(&manager, &profile.id).ok() != Some(generation)
                || proxy_reconfirmation_required(&manager, &profile.id)
            {
                return Err(invalid());
            }
            // A successful automatic recheck allows this connection. It
            // cannot transfer the saved exception to the replacement PID.
            manager
                .proxy_listener_pins
                .lock()
                .map_err(|_| invalid())?
                .entry(profile.id.clone())
                .or_insert(original);
        }
        // Keep window and notification code outside the socket checker.
        // The standalone test harness has no GUI activation context.
        let gate_recovery = if profile.allow_unverified_proxy {
            let app = app.clone();
            let current = profile.clone();
            Some(Box::new(move |block| {
                gate_proxy_recovery(&app, &current, generation, block);
            }) as Box<dyn Fn(bool) + Send + Sync>)
        } else {
            None
        };
        let message = if profile.allow_unverified_proxy {
            PROXY_RECONFIRM
        } else {
            REPLACED
        };
        let notify_overload = {
            let app = app.clone();
            let id = profile.id.clone();
            Box::new(move || {
                let manager = app.state::<TunnelManager>();
                push_tunnel_log(&app, &manager.logs, "WARN", Some(&id), OVERLOAD);
            })
        };
        let app = app.clone();
        Ok(Self(Arc::new(Owner {
            gate_recovery,
            notify_overload,
            notify_replacement: Box::new(move |id| {
                let manager = app.state::<TunnelManager>();
                push_tunnel_log(&app, &manager.logs, "WARN", Some(id), message);
                push_app_event(
                    &app,
                    &manager,
                    "WARN",
                    "tunnel",
                    "本地代理已更换",
                    message,
                    Some(id),
                );
            }),
            strict,
            current: Mutex::new(Verified {
                listener: original,
                rejected_at: None,
                manual_only: false,
            }),
            slots: Arc::new(tokio::sync::Semaphore::new(4)),
        })))
    }

    pub(super) async fn connect(&self) -> io::Result<AsyncStream> {
        let owner = self.0.clone();
        let port = owner.strict.local_proxy_port;
        let permit = owner
            .slots
            .clone()
            .acquire_owned()
            .await
            .map_err(|_| ErrorKind::BrokenPipe)?;
        let (checked, permit) =
            tokio::task::spawn_blocking(move || owner.check().map(|id| (id, permit)))
                .await
                .map_err(io::Error::other)??;
        let address = SocketAddr::from(([127, 0, 0, 1], port));
        let socket = tokio::net::TcpSocket::new_v4()?;
        // Winsock can withhold writability until much of its send queue
        // drains. Keep the loopback wakeup below the slow-reader budget.
        if self.0.strict.tunnel_mode == TunnelMode::AutoRelease {
            socket.set_send_buffer_size(4096)?;
        }
        let stream =
            tokio::time::timeout(Duration::from_secs(5), socket.connect(address)).await??;
        // A replacement between inspection and connect must never receive
        // any forwarded bytes. After this point the connected socket pins its peer.
        let current = tokio::task::spawn_blocking(move || {
            let _permit = permit;
            listener(port)
        })
        .await
        .map_err(io::Error::other)??;
        if checked != current {
            return Err(io::Error::new(ErrorKind::PermissionDenied, OWNER_CHANGED));
        }
        Ok(stream)
    }
}

impl Owner {
    fn check(&self) -> io::Result<ListenerId> {
        let id = listener(self.strict.local_proxy_port)?;
        // Serializes challenges for this endpoint only. Never held under an
        // application state lock or on a Tokio runtime worker.
        let mut state = self
            .current
            .lock()
            .map_err(|_| io::Error::other(OWNER_UNKNOWN))?;
        if state.listener == id {
            return Ok(id);
        }
        if state
            .rejected_at
            .is_some_and(|t| t.elapsed() < Duration::from_secs(3))
        {
            return Err(ErrorKind::PermissionDenied.into());
        }
        // A previous unverified exception must not silently transfer to a
        // replacement listener in a running session. Existing TCP connections
        // to the original proxy can finish independently.
        let gate = self.gate_recovery.as_ref().filter(|_| !state.manual_only);
        if let Some(update) = gate {
            update(true);
        }
        if validate_configured_proxy(&self.strict).is_err()
            || listener(self.strict.local_proxy_port).ok() != Some(id)
        {
            state.manual_only = true;
            let warn = state.rejected_at.replace(Instant::now()).is_none();
            drop(state);
            if warn {
                (self.notify_replacement)(&self.strict.id);
            }
            return Err(ErrorKind::PermissionDenied.into());
        }
        state.listener = id;
        state.rejected_at = None;
        if let Some(update) = gate {
            update(false);
        }
        Ok(id)
    }
}

// OpenSSH -R connects to this private loopback hop. It cannot inspect our
// target's identity itself. No proxy destination is ever read from the wire.
pub(super) struct StandardRelay {
    port: u16,
    task: tauri::async_runtime::JoinHandle<()>,
}

impl StandardRelay {
    pub(super) fn start(owner: ProxyOwner) -> io::Result<Self> {
        let socket = TcpListener::bind(("127.0.0.1", 0))?;
        let port = socket.local_addr()?.port();
        socket.set_nonblocking(true)?;
        let listener =
            tauri::async_runtime::block_on(async { tokio::net::TcpListener::from_std(socket) })?;
        let task = tauri::async_runtime::spawn(async move {
            // Dropping the JoinSet aborts all copies and closes their sockets.
            let mut clients = tokio::task::JoinSet::new();
            let mut last_warning: Option<Instant> = None;
            loop {
                let Ok((mut incoming, _)) = listener.accept().await else {
                    tokio::time::sleep(Duration::from_millis(100)).await;
                    continue;
                };
                while clients.try_join_next().is_some() {}
                if clients.len() >= 256 {
                    if last_warning.is_none_or(|last| last.elapsed() >= Duration::from_secs(30)) {
                        (owner.0.notify_overload)();
                        last_warning = Some(Instant::now());
                    }
                    continue;
                }
                let owner = owner.clone();
                clients.spawn(async move {
                    if let Ok(mut target) = owner.connect().await {
                        let _ = incoming.set_nodelay(true);
                        let _ = target.set_nodelay(true);
                        let _ = tokio::io::copy_bidirectional(&mut incoming, &mut target).await;
                    }
                });
            }
        });
        Ok(Self { port, task })
    }

    pub(super) fn port(&self) -> u16 {
        self.port
    }
}

impl Drop for StandardRelay {
    fn drop(&mut self) {
        self.task.abort();
    }
}

#[cfg(all(test, windows))]
mod tests {
    use super::*;

    #[test]
    fn auto_reconnect_does_not_reassign_an_exception_to_a_new_listener() {
        let pin = ListenerId {
            pid: 10,
            created: 20,
        };
        assert!(!needs_fresh_challenge(None, pin));
        assert!(!needs_fresh_challenge(Some(pin), pin));
        assert!(needs_fresh_challenge(
            Some(pin),
            ListenerId { pid: 11, ..pin }
        ));
        assert!(needs_fresh_challenge(
            Some(pin),
            ListenerId { created: 21, ..pin }
        ));
        let manager = TunnelManager::default();
        for name in ["a", "b"] {
            manager
                .proxy_listener_pins
                .lock()
                .unwrap()
                .insert(name.into(), pin);
        }
        cancel_reconnect_for_profile(&manager, "a").unwrap();
        assert_eq!(
            manager.proxy_listener_pins.lock().unwrap().get("a"),
            Some(&pin)
        );
        clear_listener_pin(&manager, "a").unwrap();
        let pins = manager.proxy_listener_pins.lock().unwrap();
        assert!(!pins.contains_key("a"));
        assert_eq!(pins.get("b"), Some(&pin));
    }

    #[test]
    fn a_bulk_start_cannot_approve_a_replaced_proxy() {
        let pin = ListenerId {
            pid: 10,
            created: 20,
        };
        let manager = TunnelManager::default();
        for id in ["blocked", "allowed"] {
            manager
                .proxy_listener_pins
                .lock()
                .unwrap()
                .insert(id.into(), pin);
            manager.reconnects.lock().unwrap().insert(
                id.into(),
                ReconnectTask {
                    profile: default_profile(),
                    attempt: ReconnectAttempt::FIRST_DISCONNECT,
                    generation: 0,
                    next_attempt_at: Instant::now(),
                },
            );
        }
        let saved = |id: &str| Profile {
            id: id.into(),
            reconnect_enabled: true,
            ..default_profile()
        };
        let (blocked, allowed) = (saved("blocked"), saved("allowed"));
        let mark = || {
            manager
                .proxy_reconfirm
                .lock()
                .unwrap()
                .insert("blocked".into())
        };
        let pinned = |id: &str| manager.proxy_listener_pins.lock().unwrap().get(id).copied();
        let retrying = |id: &str| manager.reconnects.lock().unwrap().contains_key(id);
        mark();
        // plan_new_start() has already compared the generation.
        for request in [StartRequest::Bulk(0), StartRequest::Restore] {
            let refused = prepare_new_start(&manager, &blocked, &request);
            assert_eq!(refused.err().as_deref(), Some(PROXY_RECONFIRM));
            assert!(proxy_reconfirmation_required(&manager, "blocked"));
            assert_eq!(pinned("blocked"), Some(pin));
        }
        // The next profile still starts, but the click does not drop its pin.
        let next = prepare_new_start(&manager, &allowed, &StartRequest::Bulk(0));
        assert!(next.unwrap().is_none());
        assert_eq!(pinned("allowed"), Some(pin));
        assert!(!retrying("allowed"));

        // Starting one profile explicitly approves that profile only.
        let manual = prepare_new_start(&manager, &blocked, &StartRequest::Manual);
        assert!(manual.unwrap().is_none());
        assert!(!proxy_reconfirmation_required(&manager, "blocked"));
        assert_eq!(pinned("blocked"), None);
        assert_eq!(pinned("allowed"), Some(pin));
        assert!(!retrying("blocked"));

        // A live tunnel is reported as running. Its mark and pin survive
        // both kinds of start.
        let run = |profile: &Profile| {
            let mut command = hidden_command("cmd");
            command
                .args(["/D", "/K"])
                .stdin(Stdio::piped())
                .stdout(Stdio::null());
            let child = ManagedChild::new(command.spawn().unwrap(), profile.clone()).unwrap();
            let mut children = manager.children.lock().unwrap();
            children.insert(profile.id.clone(), child);
        };
        let end = || {
            let mut children = manager.children.lock().unwrap();
            let child = children.get_mut("blocked").unwrap();
            child.kill_and_wait().unwrap();
        };
        run(&blocked);
        manager
            .proxy_listener_pins
            .lock()
            .unwrap()
            .insert("blocked".into(), pin);
        mark();
        for request in [StartRequest::Bulk(0), StartRequest::Manual] {
            let live = prepare_new_start(&manager, &blocked, &request).unwrap();
            assert_eq!(live.map(|s| s.status), Some("running"));
            assert!(proxy_reconfirmation_required(&manager, "blocked"));
            assert_eq!(pinned("blocked"), Some(pin));
        }

        // The process has just ended. "Start all" leaves its retry to the monitor,
        // which needs the entry, and still names a proxy that was not confirmed.
        end();
        let listed = || manager.children.lock().unwrap().contains_key("blocked");
        let refused = prepare_new_start(&manager, &blocked, &StartRequest::Bulk(0));
        assert_eq!(refused.err().as_deref(), Some(PROXY_RECONFIRM));
        assert!(listed());
        manager.proxy_reconfirm.lock().unwrap().clear();
        let ended = prepare_new_start(&manager, &blocked, &StartRequest::Bulk(0)).unwrap();
        assert_eq!(ended.map(|s| s.status), Some("reconnecting"));
        assert!(listed());

        // The monitor would not start a changed target or a disabled retry.
        let mut moved = blocked.clone();
        moved.ssh_port += 1;
        let mut disabled = blocked.clone();
        disabled.reconnect_enabled = false;
        for (profile, request) in [
            (&moved, StartRequest::Bulk(0)),
            (&disabled, StartRequest::Bulk(0)),
            (&blocked, StartRequest::Manual),
        ] {
            run(&blocked);
            end();
            let next = prepare_new_start(&manager, profile, &request);
            assert!(next.unwrap().is_none());
            assert!(!listed());
        }
    }

    #[test]
    fn competing_bindings_are_ambiguous_even_with_one_pid() {
        let a = ListenerId { pid: 7, created: 3 };
        let b = ListenerId { pid: 7, created: 4 };
        assert_eq!(unique([a].into_iter()).unwrap(), Some(a));
        assert_eq!(
            unique([a, b].into_iter()).unwrap_err().kind(),
            ErrorKind::AddrInUse
        );
    }

    #[test]
    fn listener_identity_changes_when_the_same_process_rebinds() {
        let sock = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = sock.local_addr().unwrap();
        let original = listener(addr.port()).unwrap();
        assert_eq!(original.pid, std::process::id());
        assert_eq!(listener(addr.port()).unwrap(), original);
        thread::sleep(Duration::from_millis(35));
        drop(sock);
        let _replacement = TcpListener::bind(addr).unwrap();
        let next = listener(addr.port()).unwrap();
        assert_eq!(original.pid, next.pid);
        assert_ne!(original.created, next.created);
    }
}
