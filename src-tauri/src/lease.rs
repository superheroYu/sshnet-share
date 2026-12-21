//! Auto-release transport. SSH stdin/stdout carry framed TCP streams and
//! heartbeat challenges. Only stderr is text. See lease_helper.py for the peer.
use super::*;
use futures_util::FutureExt;
use std::io::{self, BufReader};
use std::sync::atomic::AtomicUsize;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::{mpsc as channel, Semaphore};

const MAX_DATA: usize = 16 * 1024;
const WINDOW: usize = 16;
// The helper admits 64 clients. Allow a few already-closing proxy tasks to
// drain after the helper has made their slots available to new clients.
const MAX_STREAMS: usize = 64 + 4;
const CONNECTION_WINDOW: usize = 16;
const PING_TIMEOUT: Duration = Duration::from_secs(65);

pub(super) fn lease_command(port: u16) -> String {
    // No profile strings or secrets enter the remote shell command. Standard
    // base64 has no single quotes, and the port has already been validated.
    let script = general_purpose::STANDARD.encode(include_bytes!("lease_helper.py"));
    format!("python3 -I -B -u -c 'import base64;exec(base64.b64decode(\"{script}\"))' {port}")
}

#[derive(Clone)]
pub(super) struct LeaseHealth(Arc<Mutex<Option<Instant>>>);

impl LeaseHealth {
    pub(super) fn failed(&self) -> bool {
        self.0.lock().map_or(true, |ping| {
            ping.is_none_or(|at| at.elapsed() >= PING_TIMEOUT)
        })
    }

    fn ping(&self) {
        if let Ok(mut last) = self.0.lock() {
            if last.is_some() {
                *last = Some(Instant::now());
            }
        }
    }

    fn close(&self) {
        if let Ok(mut last) = self.0.lock() {
            *last = None;
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub(super) enum LeaseStart {
    Ready,
    Busy,
    BindDenied,
    Invalid,
}

// Fixed network-order header: type, stream ID, payload length. Bound the
// length before allocation, including when a login banner corrupts stdout.
struct Frame(u8, u32, Vec<u8>);

impl Frame {
    fn read(reader: &mut impl Read) -> io::Result<Self> {
        let mut header = [0u8; 9];
        reader.read_exact(&mut header[..1])?;
        // A partial header is a protocol error (e.g. an unexpected login banner).
        // An empty stdout is different: ssh may have failed before starting Python.
        if let Err(error) = reader.read_exact(&mut header[1..]) {
            return Err(if error.kind() == ErrorKind::UnexpectedEof {
                ErrorKind::InvalidData.into()
            } else {
                error
            });
        }
        let kind = header[0];
        let id = u32::from_be_bytes(header[1..5].try_into().unwrap());
        let len = u32::from_be_bytes(header[5..9].try_into().unwrap()) as usize;
        let valid = match kind {
            b'P' => id == 0 && len == 16,
            b'G' => id == 0 && len == 0,
            b'D' => id != 0 && (1..=MAX_DATA).contains(&len),
            b'R' | b'B' | b'E' | b'O' | b'F' | b'X' | b'W' => id != 0 && len == 0,
            _ => false,
        };
        if !valid {
            return Err(ErrorKind::InvalidData.into());
        }
        let mut payload = vec![0; len];
        reader.read_exact(&mut payload)?;
        Ok(Self(kind, id, payload))
    }

    fn write(self, writer: &mut impl Write) -> io::Result<()> {
        let mut header = [0u8; 9];
        header[0] = self.0;
        header[1..5].copy_from_slice(&self.1.to_be_bytes());
        header[5..9].copy_from_slice(&(self.2.len() as u32).to_be_bytes());
        writer.write_all(&header)?;
        writer.write_all(&self.2)
    }
}

struct Stream {
    inbox: channel::Sender<Vec<u8>>,
    credits: Arc<Semaphore>,
    task: tauri::async_runtime::JoinHandle<()>,
}

impl Drop for Stream {
    fn drop(&mut self) {
        // Includes an outstanding connect or a blocked local socket write.
        self.task.abort();
    }
}

// Per-stream W credits protect a slow destination. G credits separately bound
// bytes queued inside SSH, where a priority queue can no longer reorder them.
struct ConnectionWindow {
    slots: Semaphore,
    sent: AtomicUsize,
}

impl ConnectionWindow {
    fn acknowledge(&self) -> io::Result<()> {
        self.sent
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| n.checked_sub(1))
            .map_err(|_| io::Error::from(ErrorKind::InvalidData))?;
        self.slots.add_permits(1);
        Ok(())
    }
}

#[derive(Clone)]
struct Outbox {
    heartbeat: channel::Sender<Frame>,
    control: channel::Sender<Frame>,
    data: channel::Sender<Frame>,
    window: Arc<ConnectionWindow>,
}

struct Queues {
    heartbeat: channel::Receiver<Frame>,
    control: channel::Receiver<Frame>,
    data: channel::Receiver<Frame>,
    window: Arc<ConnectionWindow>,
}

fn queues() -> (Outbox, Queues) {
    let (heartbeat, hb) = channel::channel(1);
    let (control, ctl) = channel::channel(MAX_STREAMS * 2);
    let (data, frames) = channel::channel(MAX_STREAMS + CONNECTION_WINDOW);
    let window = Arc::new(ConnectionWindow {
        slots: Semaphore::new(CONNECTION_WINDOW),
        sent: AtomicUsize::new(0),
    });
    (
        Outbox {
            heartbeat,
            control,
            data,
            window: window.clone(),
        },
        Queues {
            heartbeat: hb,
            control: ctl,
            data: frames,
            window,
        },
    )
}

impl Queues {
    async fn next(&mut self) -> Option<Frame> {
        let frame = futures_util::select_biased! {
            heartbeat = self.heartbeat.recv().fuse() => heartbeat,
            control = self.control.recv().fuse() => control,
            data = self.data.recv().fuse() => data,
        }?;
        if frame.0 == b'D' {
            self.window.sent.fetch_add(1, Ordering::Relaxed);
        }
        Some(frame)
    }
}

impl Outbox {
    async fn send(&self, frame: Frame) -> io::Result<()> {
        let closed = |_| io::Error::from(ErrorKind::BrokenPipe);
        match frame.0 {
            b'D' => {
                // One waiting acquisition per stream. Tokio grants the shared
                // permits in FIFO order and returns them on task cancellation.
                let permit = self
                    .window
                    .slots
                    .acquire()
                    .await
                    .map_err(|_| io::Error::from(ErrorKind::BrokenPipe))?;
                self.data.send(frame).await.map_err(closed)?;
                permit.forget();
                Ok(())
            }
            b'F' => self.data.send(frame).await.map_err(closed), // after this stream's D frames
            _ => self.control.send(frame).await.map_err(closed),
        }
    }
}

impl Stream {
    fn open(id: u32, proxy_port: u16, out: Outbox) -> Self {
        let (inbox, incoming) = channel::channel(WINDOW + 1);
        let credits = Arc::new(Semaphore::new(WINDOW));
        let window = credits.clone();
        let task = tauri::async_runtime::spawn(async move {
            if bridge(id, proxy_port, incoming, window, &out)
                .await
                .is_err()
            {
                let _ = out.send(Frame(b'X', id, vec![])).await;
            }
        });
        Self {
            inbox,
            credits,
            task,
        }
    }
}

async fn bridge(
    id: u32,
    port: u16,
    mut incoming: channel::Receiver<Vec<u8>>,
    credits: Arc<Semaphore>,
    out: &Outbox,
) -> io::Result<()> {
    // Never accept a destination from the remote host. Only the profile's
    // previously validated local proxy is reachable through this transport.
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let socket = tokio::time::timeout(
        Duration::from_secs(5),
        tokio::net::TcpStream::connect(address),
    )
    .await??;
    socket.set_nodelay(true)?;
    let (mut read, mut write) = socket.into_split();
    let send = |kind, bytes| out.send(Frame(kind, id, bytes));
    let from_proxy = async {
        let mut buf = vec![0; MAX_DATA];
        loop {
            let permit = credits
                .acquire()
                .await
                .map_err(|_| io::Error::from(ErrorKind::BrokenPipe))?;
            let n = read.read(&mut buf).await?;
            if n == 0 {
                return send(b'F', vec![]).await;
            }
            permit.forget();
            send(b'D', buf[..n].to_vec()).await?;
        }
    };
    let to_proxy = async {
        while let Some(bytes) = incoming.recv().await {
            if bytes.is_empty() {
                return write.shutdown().await;
            }
            write.write_all(&bytes).await?;
            send(b'W', vec![]).await?;
        }
        Err(io::Error::from(ErrorKind::BrokenPipe))
    };
    // FIN is directional. Continue reading the response after a request EOF.
    futures_util::future::try_join(from_proxy, to_proxy).await?;
    Ok(())
}

fn dispatch(
    mut reader: impl Read,
    remote_port: u16,
    proxy_port: u16,
    out: Outbox,
    startup: mpsc::Sender<LeaseStart>,
    health: &LeaseHealth,
) -> io::Result<()> {
    let Frame(first, port, _) = Frame::read(&mut reader)?;
    if port != u32::from(remote_port) {
        return Err(ErrorKind::InvalidData.into());
    }
    match first {
        b'R' => {}
        b'B' | b'E' => {
            let _ = startup.send(if first == b'B' {
                LeaseStart::Busy
            } else {
                LeaseStart::BindDenied
            });
            return Ok(());
        }
        _ => return Err(ErrorKind::InvalidData.into()),
    }
    let mut streams = HashMap::<u32, Stream>::new();
    let mut last_id = 0;
    let mut ready = false;
    let queue = |frame| {
        out.control
            .blocking_send(frame)
            .map_err(|_| io::Error::from(ErrorKind::BrokenPipe))
    };
    loop {
        let Frame(kind, id, payload) = Frame::read(&mut reader)?;
        if kind == b'P' {
            health.ping();
            out.heartbeat
                .blocking_send(Frame(b'A', 0, payload))
                .map_err(|_| io::Error::from(ErrorKind::BrokenPipe))?;
            if !ready {
                let _ = startup.send(LeaseStart::Ready);
                ready = true;
            }
            continue;
        }
        if !ready {
            return Err(ErrorKind::InvalidData.into());
        }
        match kind {
            b'G' => out.window.acknowledge()?,
            b'O' if id > last_id => {
                last_id = id;
                streams.retain(|_, stream| !stream.task.inner().is_finished());
                if streams.len() >= MAX_STREAMS {
                    queue(Frame(b'X', id, vec![]))?;
                } else {
                    streams.insert(id, Stream::open(id, proxy_port, out.clone()));
                }
            }
            b'X' => {
                streams.remove(&id);
            }
            b'W' => {
                if let Some(stream) = streams.get(&id) {
                    if stream.credits.available_permits() < WINDOW {
                        stream.credits.add_permits(1);
                    }
                }
            }
            b'D' | b'F' => {
                if kind == b'D' {
                    // Even a late frame for a reset stream occupied one SSH slot.
                    queue(Frame(b'G', 0, vec![]))?;
                }
                if let Some(stream) = streams.get(&id) {
                    // No single slow proxy connection may block heartbeat replies.
                    if matches!(
                        stream.inbox.try_send(payload),
                        Err(channel::error::TrySendError::Full(_))
                    ) {
                        streams.remove(&id);
                        queue(Frame(b'X', id, vec![]))?;
                    }
                }
            }
            _ => return Err(ErrorKind::InvalidData.into()),
        }
    }
}

pub(super) fn start_lease(
    child: &mut ManagedChild,
    proxy_port: u16,
) -> Result<mpsc::Receiver<LeaseStart>, String> {
    let remote_port = child.profile.remote_proxy_port;
    let mut input = child
        .child
        .stdin
        .take()
        .ok_or("无法打开自动释放模式的输入通道。")?;
    let output = child
        .child
        .stdout
        .take()
        .ok_or("无法打开自动释放模式的输出通道。")?;
    let (out, mut frames) = queues();
    let (tx, rx) = mpsc::channel();
    let health = LeaseHealth(Arc::new(Mutex::new(Some(Instant::now()))));
    child.lease = Some(health.clone());
    let writer_health = health.clone();
    thread::Builder::new()
        .name("lease-writer".into())
        .spawn(move || {
            // The blocking pipe has a dedicated thread, outside the async pool.
            tauri::async_runtime::block_on(async {
                while let Some(frame) = frames.next().await {
                    if frame.write(&mut input).is_err() {
                        break;
                    }
                }
            });
            writer_health.close();
        })
        .map_err(|e| e.to_string())?;
    thread::Builder::new()
        .name("lease-reader".into())
        .spawn(move || {
            let result = dispatch(
                BufReader::new(output),
                remote_port,
                proxy_port,
                out,
                tx.clone(),
                &health,
            );
            if result.is_err_and(|e| e.kind() == ErrorKind::InvalidData) {
                let _ = tx.send(LeaseStart::Invalid);
            }
            health.close();
        })
        .map_err(|e| e.to_string())?;
    Ok(rx)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn old_profiles_default_to_standard_and_mode_changes_revoke_resume() {
        let mut json = serde_json::to_value(default_profile()).unwrap();
        json.as_object_mut().unwrap().remove("tunnelMode");
        let old: Profile = serde_json::from_value(json.clone()).unwrap();
        assert_eq!(old.tunnel_mode, TunnelMode::Standard);
        json["tunnelMode"] = "autoRelease".into();
        let auto: Profile = serde_json::from_value(json.clone()).unwrap();
        assert_eq!(auto.tunnel_mode, TunnelMode::AutoRelease);
        assert_eq!(serde_json::to_value(&auto).unwrap(), json);
        assert!(!same_resume_target(&old, &auto));
        json["tunnelMode"] = "typo".into();
        assert!(serde_json::from_value::<Profile>(json).is_err());
    }

    #[test]
    fn helper_command_is_fixed_and_carries_only_the_validated_port() {
        for auth_method in [AuthMethod::Key, AuthMethod::Agent, AuthMethod::Password] {
            let profile = Profile {
                tunnel_mode: TunnelMode::AutoRelease,
                name: "never pass the profile name to the shell".into(),
                auth_method,
                ..default_profile()
            };
            let args = build_ssh_args(&profile, Path::new("known_hosts"));
            for required in [
                "-T",
                "ClearAllForwardings=yes",
                "ForwardAgent=no",
                "EscapeChar=none",
                "StrictHostKeyChecking=yes",
                "UserKnownHostsFile=known_hosts",
            ] {
                assert!(args.iter().any(|a| a == required));
            }
            assert!(!args
                .iter()
                .any(|a| matches!(a.as_str(), "-N" | "-R" | "-L")));
            assert_eq!(args[args.len() - 2], profile.ssh_host);
            let command = args.last().unwrap();
            let script = command
                .strip_prefix("python3 -I -B -u -c 'import base64;exec(base64.b64decode(\"")
                .unwrap()
                .strip_suffix("\"))' 27890")
                .unwrap();
            assert_eq!(
                general_purpose::STANDARD.decode(script).unwrap(),
                include_bytes!("lease_helper.py")
            );
            assert!(command.len() < 24000);
        }
    }

    fn handshake(frames: Vec<Frame>) -> (Option<LeaseStart>, Option<Frame>) {
        let mut bytes = vec![];
        for frame in frames {
            frame.write(&mut bytes).unwrap();
        }
        let (out, mut ack) = queues();
        let (tx, rx) = mpsc::channel();
        let health = LeaseHealth(Arc::new(Mutex::new(None)));
        let _ = dispatch(bytes.as_slice(), 27890, 2334, out, tx, &health);
        (rx.try_recv().ok(), ack.heartbeat.try_recv().ok())
    }

    #[test]
    fn readiness_requires_exact_port_and_challenge_with_matching_response() {
        let ready = || Frame(b'R', 27890, vec![]);
        assert!(handshake(vec![ready()]).0.is_none());
        assert!(handshake(vec![
            Frame(b'R', 27891, vec![]),
            Frame(b'P', 0, vec![7; 16])
        ])
        .0
        .is_none());
        let (status, ack) = handshake(vec![ready(), Frame(b'P', 0, vec![7; 16])]);
        assert_eq!(status, Some(LeaseStart::Ready));
        let Frame(kind, id, bytes) = ack.unwrap();
        assert_eq!((kind, id, bytes), (b'A', 0, vec![7; 16]));
        assert_eq!(
            handshake(vec![Frame(b'B', 27890, vec![])]).0,
            Some(LeaseStart::Busy)
        );
        assert_eq!(
            handshake(vec![Frame(b'E', 27890, vec![])]).0,
            Some(LeaseStart::BindDenied)
        );
    }

    #[test]
    fn invalid_lengths_and_ids_are_rejected_before_reading_payload() {
        for (kind, id, len) in [
            (b'G', 1, 0),
            (b'G', 0, 1),
            (b'D', 0u32, 1u32),
            (b'D', 1, 0),
            (b'D', 1, u32::MAX),
            (b'P', 1, 16),
            (b'P', 0, 15),
            (b'X', 1, 1),
            (b'?', 2, 0),
        ] {
            let mut header = vec![kind];
            header.extend_from_slice(&id.to_be_bytes());
            header.extend_from_slice(&len.to_be_bytes());
            assert_eq!(
                Frame::read(&mut header.as_slice()).err().unwrap().kind(),
                ErrorKind::InvalidData
            );
        }
    }

    #[test]
    fn empty_stdout_and_a_partial_login_banner_are_distinct() {
        assert_eq!(
            Frame::read(&mut &b""[..]).err().unwrap().kind(),
            ErrorKind::UnexpectedEof
        );
        assert_eq!(
            Frame::read(&mut &b"Hello!"[..]).err().unwrap().kind(),
            ErrorKind::InvalidData
        );
    }

    #[test]
    fn challenge_precedes_controls_and_data_while_fin_stays_ordered() {
        tauri::async_runtime::block_on(async {
            let (out, mut rx) = queues();
            out.send(Frame(b'D', 42, vec![1])).await.unwrap();
            out.send(Frame(b'F', 42, vec![])).await.unwrap();
            out.send(Frame(b'W', 12, vec![])).await.unwrap();
            out.heartbeat
                .send(Frame(b'A', 0, vec![9; 16]))
                .await
                .unwrap();
            for kind in b"AWDF" {
                assert_eq!(rx.next().await.unwrap().0, *kind);
            }
        });
    }

    #[test]
    fn connection_budget_bounds_all_streams_and_rejects_unearned_credits() {
        tauri::async_runtime::block_on(async {
            let (out, mut rx) = queues();
            for i in 1..=CONNECTION_WINDOW {
                out.send(Frame(b'D', i as u32, vec![1; MAX_DATA]))
                    .await
                    .unwrap();
            }
            assert!(out.window.acknowledge().is_err()); // queued but not transmitted
            for _ in 0..CONNECTION_WINDOW {
                assert_eq!(rx.next().await.unwrap().0, b'D');
            }
            let mut pending = Box::pin(out.send(Frame(b'D', 32, vec![3])));
            assert!(futures_util::poll!(&mut pending).is_pending());
            out.window.acknowledge().unwrap();
            pending.await.unwrap();
            assert_eq!(rx.next().await.unwrap().1, 32);
            for _ in 0..CONNECTION_WINDOW {
                out.window.acknowledge().unwrap();
            }
            assert!(out.window.acknowledge().is_err());
            assert_eq!(out.window.slots.available_permits(), CONNECTION_WINDOW);
        });
    }

    #[test]
    fn late_data_releases_only_the_connection_credit_and_cannot_renew_a_lease() {
        let mut bytes = vec![];
        for frame in [
            Frame(b'R', 27890, vec![]),
            Frame(b'P', 0, vec![1; 16]),
            Frame(b'X', 7, vec![]),
            Frame(b'D', 7, vec![1]),
        ] {
            frame.write(&mut bytes).unwrap();
        }
        let (out, mut rx) = queues();
        let (tx, _start) = mpsc::channel();
        let health = LeaseHealth(Arc::new(Mutex::new(Some(Instant::now()))));
        let _ = dispatch(bytes.as_slice(), 27890, 2334, out, tx, &health);
        assert_eq!(rx.heartbeat.try_recv().unwrap().0, b'A');
        assert!(rx.heartbeat.try_recv().is_err());
        let Frame(kind, id, payload) = rx.control.try_recv().unwrap();
        assert_eq!((kind, id, payload), (b'G', 0, Vec::new()));
        assert!(rx.control.try_recv().is_err());
    }

    #[test]
    fn heartbeat_expiry_and_broken_pipe_are_terminal_for_this_transport() {
        let health = LeaseHealth(Arc::new(Mutex::new(Some(Instant::now() - PING_TIMEOUT))));
        assert!(health.failed());
        health.ping();
        assert!(!health.failed());
        health.close();
        health.ping();
        assert!(health.failed());
    }
}
