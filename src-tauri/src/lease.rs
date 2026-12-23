//! Auto-release transport. SSH stdin/stdout carry framed TCP streams and
//! heartbeat challenges. Only stderr is text. See lease_helper.py for the peer.
use super::*;
use futures_util::FutureExt;
use std::io::{self, BufReader};
use std::sync::atomic::AtomicBool;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::{mpsc as channel, Semaphore};

const MAX_DATA: usize = 16 * 1024;
const WINDOW: usize = 64;
const MAX_STREAMS: usize = 64;
const MAX_DRAINING: usize = MAX_STREAMS;
const CONNECTION_WINDOW: usize = 8;
const MIN_WINDOW: usize = 2;
const MAX_WINDOW: usize = 64;
const STALL_TIMEOUT: Duration = Duration::from_secs(45);
const RESERVED: usize = 4;
const SHARED: usize = 256;
const PING_TIMEOUT: Duration = Duration::from_secs(65);

impl FlowControl {
    fn ceiling(self) -> usize {
        match self {
            Self::Stable => 16,
            Self::Throughput => MAX_WINDOW,
            Self::WeakNetwork => 8,
        }
    }
}

pub(super) fn lease_command(port: u16, mode: FlowControl) -> String {
    // No profile strings or secrets enter the remote shell command.
    let suffix = match mode {
        FlowControl::Stable => "",
        FlowControl::Throughput => " --throughput",
        FlowControl::WeakNetwork => " --weak-network",
    };
    let script = general_purpose::STANDARD.encode(include_bytes!("lease_helper.py"));
    format!(
        "python3 -I -B -u -c 'import base64;exec(base64.b64decode(\"{script}\"))' {port}{suffix}"
    )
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

// Each direction has one bounded pool. Count the last 128 TCP write
// completions, not bytes merely acknowledged by SSH. Four private slots and
// four ordinary loans let a new flow demonstrate progress. A busy flow can
// borrow more, but stalled streams cannot keep taking the last fast window.
const HISTORY: usize = 128;

#[derive(Default)]
struct Ledger {
    borrowed: usize,
    mode: FlowControl,
    burst: usize,
    pending: HashMap<u32, usize>,
    recent: HashMap<u32, usize>,
    history: VecDeque<u32>,
}

impl Ledger {
    // A flow can go from full rate to a complete stall before returning
    // another W. Bound the aggregate excess once, at admission, so several
    // past high scorers cannot each keep an entire 64-frame window.
    fn split(&self) -> usize {
        self.mode.ceiling().min(40)
    }

    fn take(&mut self, id: u32) -> bool {
        let n = self.pending.get(&id).copied().unwrap_or(0);
        if n >= WINDOW {
            return false;
        }
        if n >= RESERVED {
            let score = self.recent.get(&id).copied().unwrap_or(0);
            let contended = self.borrowed > n - RESERVED;
            let split = self.split();
            if (n >= split && self.burst >= WINDOW - split)
                || self.borrowed >= SHARED
                || (contended
                    && n >= 2 * RESERVED
                    && (n >= 2 * RESERVED + score
                        || (self.borrowed >= SHARED - (WINDOW - RESERVED) && score < HISTORY / 4)))
            {
                return false;
            }
            self.borrowed += 1;
            self.burst += usize::from(n >= split);
        }
        self.pending.insert(id, n + 1);
        true
    }

    fn grant(&mut self, id: u32) {
        let split = self.split();
        let Some(n) = self.pending.get_mut(&id) else {
            return;
        };
        self.burst -= usize::from(*n > split);
        if *n > RESERVED {
            self.borrowed -= 1;
        }
        *n -= 1;
        if *n == 0 {
            self.pending.remove(&id);
        }
        self.history.push_back(id);
        *self.recent.entry(id).or_default() += 1;
        if self.history.len() > HISTORY {
            let old = self.history.pop_front().unwrap();
            let score = self.recent.get_mut(&old).unwrap();
            *score -= 1;
            if *score == 0 {
                self.recent.remove(&old);
            }
        }
    }

    fn cancel(&mut self, id: u32) {
        let retired = self.pending.remove(&id).unwrap_or(0);
        self.borrowed -= retired.saturating_sub(RESERVED);
        self.burst -= retired.saturating_sub(self.split());
    }
}

#[derive(Default)]
struct CreditPool {
    ledger: Mutex<Ledger>,
    changed: tokio::sync::Notify,
}

struct StreamCredits {
    id: u32,
    pool: Arc<CreditPool>,
}

impl StreamCredits {
    async fn acquire(&self) {
        loop {
            // Register first. A W or reset on a different stream can free a
            // shared loan even when this stream has no incoming W of its own.
            let changed = self.pool.changed.notified();
            if self.pool.ledger.lock().expect("credits").take(self.id) {
                return;
            }
            changed.await;
        }
    }

    fn cancel(&self) {
        self.pool.ledger.lock().expect("credits").cancel(self.id);
        self.pool.changed.notify_waiters();
    }

    fn grant(&self) {
        self.pool.ledger.lock().expect("credits").grant(self.id);
        self.pool.changed.notify_waiters();
    }
}

impl Drop for StreamCredits {
    fn drop(&mut self) {
        self.cancel();
    }
}

struct Stream {
    inbox: channel::Sender<Vec<u8>>,
    credits: Arc<StreamCredits>,
    local_fin: Arc<AtomicBool>,
    remote_fin: bool,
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
    ceiling: usize,
    slots: Semaphore,
    state: Mutex<Flight>,
}

// G acknowledges the oldest D on this ordered pipe. Measure at the writer,
// excluding time spent waiting for a stream or connection credit. Shrinking
// never invalidates data already in flight or permits held by another task.
struct Flight {
    pending: VecDeque<(Instant, usize)>,

    baseline: Option<Duration>,
    last_ack: Option<Instant>,
    drain_until: Option<Instant>,
    sparse: bool,
    probes: u8,
    limit: usize,
    issued: usize,
    samples: usize,
    bytes: usize,
    busy: bool,
}

impl Flight {
    fn reset_samples(&mut self) {
        self.samples = 0;
        self.bytes = 0;
        self.busy = false;
    }

    // issued includes available, acquired, queued and unacknowledged slots.
    // Retire excess permits as they come back, without blocking the reader.
    fn reconcile(&mut self, slots: &Semaphore) {
        if self.issued < self.limit {
            slots.add_permits(self.limit - self.issued);
            self.issued = self.limit;
        } else if self.issued > self.limit {
            self.issued -= slots.forget_permits(self.issued - self.limit);
        }
    }
}

impl ConnectionWindow {
    fn new(mode: FlowControl) -> Self {
        Self {
            ceiling: mode.ceiling(),
            slots: Semaphore::new(CONNECTION_WINDOW),
            state: Mutex::new(Flight {
                pending: VecDeque::with_capacity(MAX_WINDOW),

                baseline: None,
                last_ack: None,
                drain_until: None,
                sparse: false,
                probes: 0,
                limit: CONNECTION_WINDOW,
                issued: CONNECTION_WINDOW,
                samples: 0,
                bytes: 0,
                busy: false,
            }),
        }
    }

    fn before_acquire(&self, now: Instant) {
        let mut state = self.state.lock().expect("connection window");
        // Reset before handing out permits. Waiting until the pipe writer
        // sees its first frame lets a whole old fast window queue on wake.
        if state.pending.is_empty()
            && self.slots.available_permits() == state.issued
            && state
                .last_ack
                .is_some_and(|last| now.duration_since(last) > Duration::from_secs(2))
        {
            state.limit = CONNECTION_WINDOW;
            state.last_ack = None;
            state.baseline = None;
            state.drain_until = None;
            state.sparse = false;
            state.probes = 0;
            state.reset_samples();
            state.reconcile(&self.slots);
        }
    }

    fn sent(&self, size: usize, now: Instant) {
        let mut state = self.state.lock().expect("connection window");
        state.pending.push_back((now, size));
    }

    fn acknowledge(&self, now: Instant) -> io::Result<()> {
        let mut s = self
            .state
            .lock()
            .map_err(|_| io::Error::other("connection window"))?;
        let (sent, size) = s.pending.pop_front().ok_or(ErrorKind::InvalidData)?;
        s.issued -= 1;
        let delay = now.saturating_duration_since(sent);
        // A slow path delivers bursts of grants separated by an RTT. A
        // slow serializer spaces *successive* grants apart. Only the latter
        // needs an immediate minimum window. Never extend the lease here.
        let gap = s.last_ack.map(|t| now.saturating_duration_since(t));
        let sparse = gap.is_some_and(|d| d > Duration::from_millis(200));
        // G replies can wait behind a full burst in the opposite direction.
        // Allow 40 ms per slot (400 KiB/s at full frames), at least 750 ms.
        // Otherwise a healthy 1 MiB/s duplex path can collapse to two slots.
        let budget = Duration::from_millis((40 * self.ceiling as u64).max(750));
        let slow = sparse && s.sparse && delay > budget;
        s.last_ack = Some(now);
        s.sparse = sparse;
        let draining = s.drain_until.is_some_and(|t| sent < t);
        if !draining && s.drain_until.take().is_some() {
            // First packet sent after the reduction samples the new route.
            s.baseline = None;
        }
        let base = s.baseline.map_or(delay, |old| old.min(delay));
        s.baseline = Some(base);
        if slow {
            // Staggered grants on a long path can look sparse at two slots.
            // Occasionally try a third slot, without growing a sustained queue.
            s.probes = if s.limit == MIN_WINDOW && s.pending.len() < MIN_WINDOW {
                (s.probes + 1) % 8
            } else {
                0
            };
            s.limit = MIN_WINDOW + usize::from(s.probes == 7);
            s.drain_until = Some(now);
            s.reset_samples();
        } else if !draining && delay > (base * 3).max(budget) {
            // Apply one decrease per flight. There is no absolute RTT cutoff.
            s.limit = (s.limit / 2).max(MIN_WINDOW);
            s.drain_until = Some(now);
            s.reset_samples();
        } else if !draining {
            s.busy |= (s.pending.len() + 1) * 2 >= s.limit;
            s.samples += 1;
            s.bytes += size;
            if s.samples >= s.limit {
                if s.busy && s.bytes >= s.limit * 4096 {
                    s.limit = (s.limit * 2).min(self.ceiling);
                }
                s.reset_samples();
            }
        }
        s.reconcile(&self.slots);
        Ok(())
    }
}

#[derive(Clone)]
struct Outbox {
    heartbeat: channel::Sender<Frame>,
    control: channel::Sender<Frame>,
    data: channel::Sender<Frame>,
    window: Arc<ConnectionWindow>,
    pool: Arc<CreditPool>,
    pressure: Arc<Mutex<WritePressure>>,
}

struct Queues {
    heartbeat: channel::Receiver<Frame>,
    control: channel::Receiver<Frame>,
    data: channel::Receiver<Frame>,
    window: Arc<ConnectionWindow>,
}

fn queues(mode: FlowControl) -> (Outbox, Queues) {
    let (heartbeat, hb) = channel::channel(1);
    let (control, ctl) = channel::channel(MAX_STREAMS * 2);
    let (data, frames) = channel::channel(MAX_STREAMS + MAX_WINDOW);
    let window = Arc::new(ConnectionWindow::new(mode));
    (
        Outbox {
            heartbeat,
            control,
            data,
            window: window.clone(),
            pool: Arc::new(CreditPool {
                ledger: Mutex::new(Ledger {
                    mode,
                    ..Ledger::default()
                }),
                changed: tokio::sync::Notify::new(),
            }),
            pressure: Arc::default(),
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
            self.window.sent(frame.2.len(), Instant::now());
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
                self.window.before_acquire(Instant::now());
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
    fn draining(&self) -> bool {
        self.remote_fin && self.local_fin.load(Ordering::Acquire)
    }

    fn open(id: u32, owner: ProxyOwner, out: Outbox) -> Self {
        let (inbox, incoming) = channel::channel(WINDOW + 1);
        let credits = Arc::new(StreamCredits {
            id,
            pool: out.pool.clone(),
        });
        let window = credits.clone();
        let local_fin = Arc::new(AtomicBool::new(false));
        let fin = local_fin.clone();
        let task = tauri::async_runtime::spawn(async move {
            if bridge(id, owner, incoming, &window, &out, &fin)
                .await
                .is_err()
            {
                // The peer discards W on reset. Release loans even if no
                // new O ever arrives to retire this task from the stream map.
                window.cancel();
                let _ = out.send(Frame(b'X', id, vec![])).await;
            }
        });
        Self {
            inbox,
            credits,
            local_fin,
            remote_fin: false,
            task,
        }
    }
}

// A TCP receiver may drain its userspace buffer or wait for a receive
// window update without making the sender writable for several minutes.
// Use the short stall budget only under sustained, concurrent backpressure.
#[derive(Default)]
struct WritePressure {
    waiting: usize,
    last_full: Option<Instant>,
}

impl WritePressure {
    fn limit(&mut self, now: Instant) -> Duration {
        if self.waiting >= MAX_STREAMS / 2 {
            self.last_full = Some(now);
        }
        if self
            .last_full
            .is_some_and(|t| now.duration_since(t) <= STALL_TIMEOUT)
        {
            STALL_TIMEOUT
        } else {
            Duration::from_secs(300)
        }
    }
}

struct WaitingWrite<'a>(&'a Mutex<WritePressure>);

impl Drop for WaitingWrite<'_> {
    fn drop(&mut self) {
        self.0.lock().expect("write pressure").waiting -= 1;
    }
}

async fn write_some(
    socket: &mut tokio::net::tcp::OwnedWriteHalf,
    buffer: &[u8],
    pressure: &Mutex<WritePressure>,
) -> io::Result<usize> {
    let began = Instant::now();
    let write = socket.write(buffer);
    futures_util::pin_mut!(write);
    if let Ok(n) = tokio::time::timeout(Duration::from_secs(1), &mut write).await {
        return n;
    }
    pressure.lock().expect("write pressure").waiting += 1;
    let _waiting = WaitingWrite(pressure);
    loop {
        let limit = pressure
            .lock()
            .expect("write pressure")
            .limit(Instant::now());
        let remaining = limit.saturating_sub(began.elapsed());
        if remaining.is_zero() {
            return Err(ErrorKind::TimedOut.into());
        }
        if let Ok(n) = tokio::time::timeout(remaining.min(Duration::from_secs(2)), &mut write).await
        {
            return n;
        }
    }
}

async fn bridge(
    id: u32,
    owner: ProxyOwner,
    mut incoming: channel::Receiver<Vec<u8>>,
    credits: &StreamCredits,
    out: &Outbox,
    local_fin: &AtomicBool,
) -> io::Result<()> {
    let socket = owner.connect().await?;
    socket.set_nodelay(true)?;
    let (mut read, mut write) = socket.into_split();
    let send = |kind, bytes| out.send(Frame(kind, id, bytes));
    let from_proxy = async {
        let mut buf = vec![0; MAX_DATA];
        loop {
            let n = read.read(&mut buf).await?;
            if n == 0 {
                local_fin.store(true, Ordering::Release);
                return send(b'F', vec![]).await;
            }
            // Only the receiver knows whether a TCP write is advancing.
            // Missing a whole-frame W does not establish a stalled socket.
            credits.acquire().await;
            send(b'D', buf[..n].to_vec()).await?;
        }
    };
    let to_proxy = async {
        while let Some(bytes) = incoming.recv().await {
            if bytes.is_empty() {
                return write.shutdown().await;
            }
            // Only time out a blocked write, never an idle or half-closed
            // connection. Every partial write restarts the progress timer.
            let mut rest = bytes.as_slice();
            while !rest.is_empty() {
                let n =
                    write_some(&mut write, &rest[..rest.len().min(4096)], &out.pressure).await?;
                if n == 0 {
                    return Err(ErrorKind::WriteZero.into());
                }
                rest = &rest[n..];
            }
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
    owner: Option<ProxyOwner>,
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
            b'G' => out.window.acknowledge(Instant::now())?,
            b'O' if id > last_id => {
                last_id = id;
                streams.retain(|_, stream| !stream.task.inner().is_finished());
                // A full batch of old streams can still be flushing a FIN while
                // the next batch's O frames arrive in the same SSH packet.
                if streams.len() >= MAX_STREAMS + MAX_DRAINING
                    || (streams.len() >= MAX_STREAMS
                        && streams.values().filter(|s| !s.draining()).count() >= MAX_STREAMS)
                {
                    queue(Frame(b'X', id, vec![]))?;
                } else {
                    streams.insert(
                        id,
                        Stream::open(
                            id,
                            owner.clone().ok_or(ErrorKind::PermissionDenied)?,
                            out.clone(),
                        ),
                    );
                }
            }
            b'X' => {
                streams.remove(&id);
            }
            b'W' => {
                if let Some(stream) = streams.get(&id) {
                    stream.credits.grant();
                }
            }
            b'D' | b'F' => {
                if kind == b'D' {
                    // Even a late frame for a reset stream occupied one SSH slot.
                    queue(Frame(b'G', 0, vec![]))?;
                }
                if let Some(stream) = streams.get_mut(&id) {
                    if kind == b'F' {
                        stream.remote_fin = true;
                    }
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

pub(super) fn start_lease(child: &mut ManagedChild) -> Result<mpsc::Receiver<LeaseStart>, String> {
    let remote_port = child.profile.remote_proxy_port;
    let owner = child.proxy_owner.clone().ok_or("本地代理尚未验证。")?;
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
    let (out, mut frames) = queues(child.profile.flow_control);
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
                Some(owner),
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
    fn proxy_exception_is_opt_in_and_changes_restart_authorization() {
        let mut json = serde_json::to_value(default_profile()).unwrap();
        for key in [
            "allowUnverifiedProxy",
            "helperStartupTimeoutSeconds",
            "flowControl",
        ] {
            json.as_object_mut().unwrap().remove(key);
        }
        let mut p: Profile = serde_json::from_value(json).unwrap();
        assert!(!p.allow_unverified_proxy);
        assert_eq!(p.flow_control, FlowControl::Stable);
        assert_eq!(p.helper_startup_timeout_seconds, 30);
        p.ssh_host = "localhost".into();
        p.ssh_user = "test".into();
        let original = p.clone();
        for (timeout, valid) in [(4, false), (5, true), (180, true), (181, false)] {
            p.helper_startup_timeout_seconds = timeout;
            assert_eq!(validate_profile(&p).is_ok(), valid);
            assert!(same_resume_target(&original, &p));
        }
        p.allow_unverified_proxy = true;
        assert!(!same_resume_target(&original, &p));
    }

    #[test]
    fn busy_streams_share_memory_and_leave_a_private_reserve() {
        let mut l = Ledger::default();
        for _ in 0..8 {
            for id in 0..MAX_STREAMS as u32 {
                assert!(l.take(id));
            }
        }
        assert_eq!(l.borrowed, SHARED);
        assert!(!l.take(1));
        l.cancel(1);
        l.grant(1);
        assert_eq!(l.borrowed, SHARED - 4);
        for id in 0..MAX_STREAMS as u32 {
            l.cancel(id);
        }
        assert_eq!(l.borrowed, 0);
    }

    #[test]
    fn sixteen_stalled_streams_leave_room_for_a_productive_stream() {
        let mut l = Ledger {
            mode: FlowControl::Throughput,
            ..Ledger::default()
        };
        for _ in 0..HISTORY {
            assert!(l.take(99));
            l.grant(99);
        }
        // This flow is already active when the cold readers arrive.
        for _ in 0..8 {
            assert!(l.take(99));
        }
        for id in 1..=16 {
            while l.take(id) {}
            assert_eq!(l.pending[&id], 8);
        }
        for _ in 8..WINDOW {
            assert!(l.take(99));
        }
        assert!(!l.take(99));
        assert!(l.borrowed <= SHARED);
        for id in 1..=1000 {
            l.cancel(id);
            assert!(l.take(id));
            l.grant(id);
        }
        assert!(l.recent.len() <= HISTORY);
        assert!(l.pending.is_empty());
        assert_eq!(l.borrowed, 0);
    }

    #[test]
    fn former_high_scorers_cannot_keep_a_full_burst_each() {
        for (mode, parked, minimum) in [
            (FlowControl::Throughput, 5, 40),
            (FlowControl::Stable, 16, 16),
            (FlowControl::WeakNetwork, 16, 8),
        ] {
            let mut l = Ledger {
                mode,
                ..Ledger::default()
            };
            for id in 1..=parked + 1 {
                for _ in 0..HISTORY {
                    assert!(l.take(id));
                    l.grant(id);
                }
                while l.take(id) {}
                assert!(l.pending[&id] >= minimum);
                assert!(l.borrowed <= SHARED);
                assert!(l.burst <= WINDOW - minimum);
            }
            for id in 1..=parked + 1 {
                l.grant(id);
                l.cancel(id);
                l.cancel(id);
            }
            assert_eq!((l.borrowed, l.burst), (0, 0));
        }
    }

    #[test]
    fn old_boolean_migrates_to_stable_for_both_values() {
        for value in [true, false] {
            let profile: Profile =
                serde_json::from_value(serde_json::json!({"limitInFlight":value})).unwrap();
            assert_eq!(profile.flow_control, FlowControl::Stable);
        }
    }

    #[test]
    fn full_bursts_grow_to_the_profile_limit_even_after_three_seconds() {
        for (rtt_ms, mode, cap) in [
            (20, FlowControl::Stable, 16),
            (100, FlowControl::Stable, 16),
            (200, FlowControl::Throughput, 64),
            (500, FlowControl::Throughput, 64),
            (3200, FlowControl::Throughput, 64),
            (3200, FlowControl::Stable, 16),
            (1200, FlowControl::WeakNetwork, 8),
        ] {
            let window = ConnectionWindow::new(mode);
            let mut now = Instant::now();
            for _ in 0..4 {
                let n = window.slots.available_permits();
                for _ in 0..n {
                    window.slots.try_acquire().unwrap().forget();
                    window.sent(MAX_DATA, now);
                }
                now += Duration::from_millis(rtt_ms);
                for _ in 0..n {
                    window.acknowledge(now).unwrap();
                }
            }
            assert_eq!(window.slots.available_permits(), cap);
        }
    }

    #[test]
    fn changed_path_can_recover_without_going_idle() {
        let w = ConnectionWindow::new(FlowControl::Throughput);
        let mut now = Instant::now();
        for delay in [20, 20, 1200, 1200, 1200, 1200, 1200, 1200, 1200, 1200, 1200] {
            let slots = w.slots.available_permits();
            for _ in 0..slots {
                w.slots.try_acquire().unwrap().forget();
                w.sent(MAX_DATA, now);
            }
            now += Duration::from_millis(delay);
            for _ in 0..slots {
                w.acknowledge(now).unwrap();
            }
        }
        assert_eq!(w.slots.available_permits(), MAX_WINDOW);
    }

    #[test]
    fn pressure_hysteresis_covers_the_entire_blocked_batch() {
        let mut state = WritePressure::default();
        let t = Instant::now();
        assert!(state.limit(t) > Duration::from_secs(75));
        state.waiting = 32;
        assert_eq!(state.limit(t), STALL_TIMEOUT);
        state.waiting = 1;
        assert_eq!(state.limit(t + Duration::from_secs(40)), STALL_TIMEOUT);
        assert_eq!(
            state.limit(t + Duration::from_secs(46)),
            Duration::from_secs(300)
        );
    }

    #[test]
    fn helper_command_only_takes_the_validated_port_and_fixed_flag() {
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
            for (mode, flag) in [
                (FlowControl::Throughput, "--throughput"),
                (FlowControl::WeakNetwork, "--weak-network"),
            ] {
                let variant = lease_command(27890, mode);
                assert_eq!(variant, format!("{command} {flag}"));
                assert!(variant.len() < 24000);
            }
        }
    }

    fn handshake(frames: Vec<Frame>) -> (Option<LeaseStart>, Option<Frame>) {
        let mut bytes = vec![];
        for frame in frames {
            frame.write(&mut bytes).unwrap();
        }
        let (out, mut ack) = queues(FlowControl::Stable);
        let (tx, rx) = mpsc::channel();
        let health = LeaseHealth(Arc::new(Mutex::new(None)));
        let _ = dispatch(bytes.as_slice(), 27890, None, out, tx, &health);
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
            let (out, mut rx) = queues(FlowControl::Stable);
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
            let (out, mut rx) = queues(FlowControl::Stable);
            for i in 1..=CONNECTION_WINDOW {
                out.send(Frame(b'D', i as u32, vec![1; MAX_DATA]))
                    .await
                    .unwrap();
            }
            assert!(out.window.acknowledge(Instant::now()).is_err()); // queued but not transmitted
            for _ in 0..CONNECTION_WINDOW {
                assert_eq!(rx.next().await.unwrap().0, b'D');
            }
            let mut pending = Box::pin(out.send(Frame(b'D', 32, vec![3])));
            assert!(futures_util::poll!(&mut pending).is_pending());
            out.window.acknowledge(Instant::now()).unwrap();
            pending.await.unwrap();
            assert_eq!(rx.next().await.unwrap().1, 32);
            for _ in 0..CONNECTION_WINDOW {
                out.window.acknowledge(Instant::now()).unwrap();
            }
            assert!(out.window.acknowledge(Instant::now()).is_err());
            assert_eq!(out.window.slots.available_permits(), CONNECTION_WINDOW * 2);
        });
    }

    #[test]
    fn opposite_direction_serialization_does_not_collapse_a_fast_window() {
        let w = ConnectionWindow::new(FlowControl::Throughput);
        let mut now = Instant::now();
        for _ in 0..3 {
            let slots = w.slots.available_permits();
            for _ in 0..slots {
                w.slots.try_acquire().unwrap().forget();
                w.sent(MAX_DATA, now);
            }
            now += Duration::from_millis(100);
            for _ in 0..slots {
                w.acknowledge(now).unwrap();
            }
        }
        for _ in 0..MAX_WINDOW {
            w.slots.try_acquire().unwrap().forget();
            w.sent(MAX_DATA, now);
        }
        // A pair of spaced acknowledgements followed by a burst.
        for i in 0..MAX_WINDOW {
            let delay = if i == 0 { 800 } else { 1300 };
            w.acknowledge(now + Duration::from_millis(delay)).unwrap();
        }
        assert_eq!(w.slots.available_permits(), MAX_WINDOW);
    }

    #[test]
    fn idle_resumption_limits_the_queue_before_the_writer_wakes() {
        tauri::async_runtime::block_on(async {
            let (out, mut rx) = queues(FlowControl::Stable);
            {
                let mut state = out.window.state.lock().unwrap();
                state.limit = MAX_WINDOW;
                state.last_ack = Some(Instant::now() - Duration::from_secs(3));
                state.reconcile(&out.window.slots);
            }
            for id in 1..=CONNECTION_WINDOW as u32 {
                out.send(Frame(b'D', id, vec![0; MAX_DATA])).await.unwrap();
            }
            let mut ninth = Box::pin(out.send(Frame(b'D', 9, vec![1])));
            assert!(futures_util::poll!(&mut ninth).is_pending());
            rx.next().await.unwrap();
            out.window.acknowledge(Instant::now()).unwrap();
            ninth.await.unwrap();
        });
    }

    #[test]
    fn saturated_fast_rounds_grow_but_congestion_drains_without_inventing_credit() {
        let window = ConnectionWindow::new(FlowControl::Throughput);
        let mut now = Instant::now();
        for target in [8, 16, 32, 64] {
            for _ in 0..target {
                window.slots.try_acquire().unwrap().forget();
                window.sent(MAX_DATA, now);
            }
            now += Duration::from_millis(200);
            for _ in 0..target {
                window.acknowledge(now).unwrap();
            }
            assert_eq!(
                window.slots.available_permits(),
                (target * 2).min(MAX_WINDOW)
            );
        }
        for _ in 0..MAX_WINDOW {
            window.slots.try_acquire().unwrap().forget();
            window.sent(MAX_DATA, now);
        }
        for i in 1..=MAX_WINDOW {
            window.acknowledge(now + Duration::from_secs(3)).unwrap();
            assert_eq!(
                window.slots.available_permits(),
                (MAX_WINDOW / 2).saturating_sub(MAX_WINDOW - i)
            );
        }
        window.before_acquire(now + Duration::from_secs(6));
        window.slots.try_acquire().unwrap().forget();
        window.sent(10, now + Duration::from_secs(6));
        assert_eq!(window.slots.available_permits(), CONNECTION_WINDOW - 1);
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
        let (out, mut rx) = queues(FlowControl::Stable);
        let (tx, _start) = mpsc::channel();
        let health = LeaseHealth(Arc::new(Mutex::new(Some(Instant::now()))));
        let _ = dispatch(bytes.as_slice(), 27890, None, out, tx, &health);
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
