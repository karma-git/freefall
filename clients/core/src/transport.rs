//! The WebSocket to the brain, and an in-memory pair for tests.
//!
//! The skeleton speaks plain `ws://` to a brain on this machine only
//! (127.0.0.1, ::1 or localhost). A remote brain over `wss://` is a later,
//! opt-in step.

use std::io::{self, ErrorKind, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, TryRecvError, channel, sync_channel};
use std::time::{Duration, Instant};

use tungstenite::{Message, WebSocket};

use crate::protocol::SESSION_PATH;

#[derive(Debug, Clone, PartialEq)]
pub enum Incoming {
    Text(String),
    Binary(Vec<u8>),
    Closed,
}

pub trait Transport {
    fn send_text(&mut self, text: String) -> Result<(), String>;
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String>;
    /// None when nothing arrived within `timeout`.
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String>;
    /// The reason the brain gave when it closed the connection, if any.
    fn close_reason(&self) -> Option<String> {
        None
    }
}

/// Parse `ws://HOST:PORT/v1/session` and refuse anything that is not loopback.
/// Returns every resolved loopback address with IPv4 ahead of IPv6 (`localhost`
/// resolves to both `::1` and `127.0.0.1` on Windows and macOS, while the brain
/// binds `127.0.0.1`).
pub fn loopback_addrs(url: &str) -> Result<Vec<SocketAddr>, String> {
    let rest = url
        .strip_prefix("ws://")
        .ok_or("only ws:// to a local brain is supported")?;
    let (authority, path) = rest
        .split_once('/')
        .map(|(a, p)| (a, format!("/{p}")))
        .unwrap_or((rest, String::new()));
    if path != SESSION_PATH {
        return Err(format!("brain URL must end in {SESSION_PATH}"));
    }
    if authority.contains('@') {
        return Err("no credentials in the brain URL".into());
    }
    let mut addrs: Vec<SocketAddr> = authority
        .to_socket_addrs()
        .map_err(|e| format!("bad brain address: {e}"))?
        .collect();
    if addrs.is_empty() {
        return Err("bad brain address".into());
    }
    if !addrs.iter().all(|a| a.ip().is_loopback()) {
        return Err("the brain must be on this machine (loopback)".into());
    }
    order_loopback_addrs(&mut addrs);
    Ok(addrs)
}

/// Prefer IPv4 loopback ahead of IPv6 while preserving relative order: the
/// brain binds `127.0.0.1` by default, and on Windows a refused `::1` connect
/// waits out ~2 s of OS retries before failing.
fn order_loopback_addrs(addrs: &mut [SocketAddr]) {
    addrs.sort_by_key(|a| !a.is_ipv4());
}

/// Parse `ws://HOST:PORT/v1/session` and return the first loopback address.
pub fn loopback_addr(url: &str) -> Result<SocketAddr, String> {
    loopback_addrs(url).map(|addrs| addrs[0])
}

/// Connect to the first reachable address in `addrs` within the shared
/// `timeout`, dividing the remaining budget across remaining addresses so a
/// slow refused IPv6 loopback on Windows still leaves time for `127.0.0.1`.
fn connect_loopback(addrs: &[SocketAddr], timeout: Duration) -> Result<(TcpStream, SocketAddr), String> {
    if addrs.is_empty() {
        return Err("bad brain address".into());
    }
    if !addrs.iter().all(|a| a.ip().is_loopback()) {
        return Err("the brain must be on this machine (loopback)".into());
    }
    let deadline = deadline_after(timeout);
    let mut last_err = None;
    for (i, addr) in addrs.iter().enumerate() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        let left = (addrs.len() - i) as u32;
        let step = (remaining / left).max(Duration::from_nanos(1));
        match TcpStream::connect_timeout(addr, step) {
            Ok(stream) => return Ok((stream, *addr)),
            Err(e) => last_err = Some(e),
        }
    }
    let reason = last_err.map_or_else(|| "timed out".into(), |e| e.to_string());
    Err(format!("cannot reach the brain: {reason}"))
}

/// A plain HTTP answer means something else owns the port (Docker Desktop on
/// 8765 in issue 1048): name that instead of a bare HTTP status.
fn handshake_error<R: tungstenite::handshake::HandshakeRole>(
    addr: SocketAddr,
    error: tungstenite::HandshakeError<R>,
) -> String {
    match error {
        tungstenite::HandshakeError::Failure(tungstenite::Error::Http(response)) => format!(
            "something other than a Freefall brain answered on {addr} (HTTP {}). \
             Another program may own that port: start the brain with --port and pass --brain with the same port.",
            response.status().as_u16()
        ),
        tungstenite::HandshakeError::Failure(other) => format!("handshake failed: {other}"),
        tungstenite::HandshakeError::Interrupted(_) => "handshake failed: interrupted".into(),
    }
}

/// Chunks the reader thread may hand over before it waits for `recv` to catch
/// up (at most 64 KiB each), so a busy brain is held back by TCP, not memory.
const PIPE_CHUNKS: usize = 64;

/// `timeout` from now, or a year from now when that would overflow.
pub(crate) fn deadline_after(timeout: Duration) -> Instant {
    let now = Instant::now();
    now.checked_add(timeout)
        .or_else(|| now.checked_add(Duration::from_secs(365 * 24 * 3600)))
        .unwrap_or(now)
}

/// The reader thread is gone without saying why (it always sends one last
/// message before it exits), so the stream cannot be trusted to have ended.
fn reader_gone() -> io::Error {
    io::Error::other("stopped without an end of stream")
}

/// The brain socket's bytes, read by a thread of their own.
///
/// The socket is never polled with a read timeout (SO_RCVTIMEO). On Windows a
/// blocking recv that times out leaves the socket in an indeterminate state,
/// and a later call failed with WSA_IO_PENDING ("Overlapped I/O operation is
/// in progress", os error 997), which ended the session. Instead one thread
/// blocks in `read` with no timeout and hands each chunk over a channel;
/// `recv` waits on the channel for at most its timeout. Writes stay blocking
/// writes on the socket, as before. Dropping the pipe shuts the socket down;
/// the thread ends when the brain closes its end (on Windows, a shutdown does
/// not wake a read that is already blocked, so a brain that hangs with the
/// socket open keeps one parked thread until it closes or exits).
struct Pipe {
    tcp: TcpStream,
    rx: Receiver<io::Result<Vec<u8>>>,
    buf: Vec<u8>,
    pos: usize,
    /// The reader thread stopped: end of stream, or the error in `err`.
    done: bool,
    /// The reader's error, handed to the next read once.
    err: Option<io::Error>,
    /// While set (the handshake), reads wait for data until this instant.
    block_until: Option<Instant>,
}

impl Pipe {
    fn new(tcp: TcpStream) -> io::Result<Pipe> {
        let mut reader = tcp.try_clone()?;
        let (tx, rx) = sync_channel(PIPE_CHUNKS);
        std::thread::Builder::new()
            .name("brain-socket-reader".into())
            .spawn(move || {
                let mut chunk = vec![0u8; 64 * 1024];
                loop {
                    let (msg, last) = match reader.read(&mut chunk) {
                        Ok(0) => (Ok(Vec::new()), true),
                        Ok(n) => (Ok(chunk[..n].to_vec()), false),
                        Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                        Err(e) => (Err(e), true),
                    };
                    if tx.send(msg).is_err() || last {
                        return; // the transport is gone, or the socket is done
                    }
                }
            })?;
        Ok(Pipe {
            tcp,
            rx,
            buf: Vec::new(),
            pos: 0,
            done: false,
            err: None,
            block_until: None,
        })
    }

    /// Wait up to `timeout` for bytes (or the end of the stream) to read.
    fn wait(&mut self, timeout: Duration) {
        if self.pos < self.buf.len() || self.done {
            return;
        }
        match self.rx.recv_timeout(timeout) {
            Ok(next) => self.take(next),
            Err(RecvTimeoutError::Timeout) => {}
            Err(RecvTimeoutError::Disconnected) => self.take(Err(reader_gone())),
        }
    }

    fn take(&mut self, next: io::Result<Vec<u8>>) {
        match next {
            Ok(bytes) if bytes.is_empty() => self.done = true,
            Ok(bytes) => {
                self.buf = bytes;
                self.pos = 0;
            }
            Err(e) => {
                self.done = true;
                // A socket timeout here must never read as "no data yet": those
                // kinds become Other. Every other kind is kept (a reset after a
                // close still reads as the connection closing).
                let kind = match e.kind() {
                    ErrorKind::WouldBlock | ErrorKind::TimedOut | ErrorKind::Interrupted => ErrorKind::Other,
                    kind => kind,
                };
                self.err = Some(io::Error::new(kind, format!("brain socket reader: {e}")));
            }
        }
    }
}

impl Read for Pipe {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if let Some(e) = self.err.take() {
            return Err(e);
        }
        if self.pos >= self.buf.len() && !self.done {
            let next = match self.block_until {
                Some(until) => self
                    .rx
                    .recv_timeout(until.saturating_duration_since(Instant::now()))
                    .map_err(|e| match e {
                        RecvTimeoutError::Timeout => Some(io::Error::from(ErrorKind::TimedOut)),
                        RecvTimeoutError::Disconnected => None,
                    }),
                None => self.rx.try_recv().map_err(|e| match e {
                    TryRecvError::Empty => Some(io::Error::from(ErrorKind::WouldBlock)),
                    TryRecvError::Disconnected => None,
                }),
            };
            match next {
                Ok(next) => self.take(next),
                Err(None) => self.take(Err(reader_gone())),
                Err(Some(e)) => return Err(e),
            }
            if let Some(e) = self.err.take() {
                return Err(e);
            }
        }
        let n = out.len().min(self.buf.len() - self.pos);
        out[..n].copy_from_slice(&self.buf[self.pos..self.pos + n]);
        self.pos += n;
        Ok(n)
    }
}

impl Write for Pipe {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.tcp.write(bytes)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.tcp.flush()
    }
}

impl Drop for Pipe {
    fn drop(&mut self) {
        // Wakes the reader thread out of its blocking read so it can exit.
        let _ = self.tcp.shutdown(Shutdown::Both);
    }
}

pub struct WsTransport {
    ws: WebSocket<Pipe>,
    close_reason: Option<String>,
}

/// A write that cannot finish for this long means the brain has stopped
/// reading (a wedged planner, a full socket buffer). Long enough to ride out
/// a slow planner turn, short enough that a wedged brain does not hang the
/// client forever with nothing on screen and no way out but Ctrl-C.
pub const WRITE_TIMEOUT: Duration = Duration::from_secs(30);

impl WsTransport {
    pub fn connect(url: &str, timeout: Duration) -> Result<Self, String> {
        Self::connect_with(url, timeout, WRITE_TIMEOUT)
    }

    /// `write_timeout` bounds one frame write; tests use a short one.
    pub fn connect_with(url: &str, timeout: Duration, write_timeout: Duration) -> Result<Self, String> {
        let addrs = loopback_addrs(url)?;
        let (stream, addr) = connect_loopback(&addrs, timeout)?;
        stream.set_nodelay(true).ok();
        // Writes stay blocking writes on the socket, bounded by SO_SNDTIMEO; a
        // write that times out ends the session (see `send_error`). Reads never
        // use a socket timeout: the reader thread in `Pipe` waits instead.
        stream
            .set_write_timeout(Some(write_timeout))
            .map_err(|e| e.to_string())?;
        let mut pipe = Pipe::new(stream).map_err(|e| e.to_string())?;
        pipe.block_until = Some(deadline_after(timeout));
        let (mut ws, _resp) = tungstenite::client::client(url, pipe).map_err(|e| handshake_error(addr, e))?;
        ws.get_mut().block_until = None;
        Ok(WsTransport { ws, close_reason: None })
    }
}

/// A write that timed out means the brain is not reading: say so, rather
/// than the bare OS error, and end the session instead of hanging.
fn send_error(e: tungstenite::Error) -> String {
    if let tungstenite::Error::Io(io) = &e
        && matches!(io.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut)
    {
        return "the brain stopped reading (write timed out)".into();
    }
    e.to_string()
}

#[cfg(test)]
impl WsTransport {
    fn socket_read_timeout(&self) -> Option<Duration> {
        self.ws.get_ref().tcp.read_timeout().unwrap()
    }
}

impl Transport for WsTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.ws.send(Message::text(text)).map_err(send_error)
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.ws.send(Message::binary(bytes)).map_err(send_error)
    }
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        // At least 1 ms, as when recv waited with SO_RCVTIMEO: bytes the brain
        // already sent still get read by a zero-timeout recv.
        let deadline = deadline_after(timeout.max(Duration::from_millis(1)));
        loop {
            return match self.ws.read() {
                Ok(Message::Text(t)) => Ok(Some(Incoming::Text(t.as_str().to_string()))),
                Ok(Message::Binary(b)) => Ok(Some(Incoming::Binary(b.to_vec()))),
                Ok(Message::Close(frame)) => {
                    self.close_reason = frame.map(|f| f.reason.to_string()).filter(|r| !r.is_empty());
                    Ok(Some(Incoming::Closed))
                }
                Ok(_) => continue, // ping/pong: tungstenite answers on the next write
                // Only the pipe says WouldBlock (nothing buffered yet); a timeout
                // from the socket itself is an error, not "nothing arrived".
                Err(tungstenite::Error::Io(e)) if e.kind() == ErrorKind::WouldBlock => {
                    let left = deadline.saturating_duration_since(Instant::now());
                    if left.is_zero() {
                        return Ok(None);
                    }
                    self.ws.get_mut().wait(left);
                    continue;
                }
                Err(tungstenite::Error::ConnectionClosed | tungstenite::Error::AlreadyClosed) => {
                    Ok(Some(Incoming::Closed))
                }
                Err(e) => Err(e.to_string()),
            };
        }
    }
    fn close_reason(&self) -> Option<String> {
        self.close_reason.clone()
    }
}

/// One end of an in-memory connection.
pub struct MemTransport {
    tx: Sender<Incoming>,
    rx: Receiver<Incoming>,
}

/// (client end, brain end).
pub fn mem_pair() -> (MemTransport, MemTransport) {
    let (a_tx, a_rx) = channel();
    let (b_tx, b_rx) = channel();
    (MemTransport { tx: a_tx, rx: b_rx }, MemTransport { tx: b_tx, rx: a_rx })
}

impl Transport for MemTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.tx.send(Incoming::Text(text)).map_err(|_| "peer gone".into())
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.tx.send(Incoming::Binary(bytes)).map_err(|_| "peer gone".into())
    }
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        match self.rx.recv_timeout(timeout) {
            Ok(m) => Ok(Some(m)),
            Err(RecvTimeoutError::Timeout) => Ok(None),
            Err(RecvTimeoutError::Disconnected) => Ok(Some(Incoming::Closed)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_loopback_brains() {
        assert!(loopback_addr("ws://127.0.0.1:8765/v1/session").is_ok());
        assert!(loopback_addr("ws://[::1]:8765/v1/session").is_ok());
        assert!(loopback_addr("ws://10.0.0.2:8765/v1/session").is_err());
        assert!(loopback_addr("ws://8.8.8.8:80/v1/session").is_err());
        assert!(loopback_addr("wss://127.0.0.1:8765/v1/session").is_err());
        assert!(loopback_addr("ws://127.0.0.1:8765/other").is_err());
        let with_credentials = format!("ws://user{}127.0.0.1:8765/v1/session", '@');
        assert!(loopback_addr(&with_credentials).is_err());
        assert!(!loopback_addrs("ws://localhost:8765/v1/session").unwrap().is_empty());
    }

    #[test]
    fn connect_falls_back_across_loopback_addresses() {
        use std::net::TcpListener;

        let live = TcpListener::bind("127.0.0.1:0").unwrap();
        let live_addr = live.local_addr().unwrap();
        let dead = TcpListener::bind("127.0.0.1:0").unwrap();
        let dead_addr = dead.local_addr().unwrap();
        drop(dead);

        let server = std::thread::spawn(move || live.accept().unwrap());
        let (stream, chosen) = connect_loopback(&[dead_addr, live_addr], Duration::from_secs(5)).unwrap();
        assert_eq!(chosen, live_addr);
        assert_eq!(stream.peer_addr().unwrap(), live_addr);
        server.join().unwrap();
    }

    #[test]
    fn connect_never_tries_a_list_with_a_non_loopback_address() {
        use std::net::TcpListener;

        // A live loopback brain is first in the list; one entry is off the
        // machine. The whole list is refused before any connect, so the
        // listener never sees a connection.
        let live = TcpListener::bind("127.0.0.1:0").unwrap();
        live.set_nonblocking(true).unwrap();
        let live_addr = live.local_addr().unwrap();
        let remote: SocketAddr = "10.0.0.2:8765".parse().unwrap();
        let err = connect_loopback(&[live_addr, remote], Duration::from_secs(1)).unwrap_err();
        assert!(err.contains("loopback"), "{err}");
        assert!(live.accept().is_err(), "a connection reached the listener");
        // IPv4-mapped loopback is not loopback to std: refused, as before.
        assert!(loopback_addrs("ws://[::ffff:127.0.0.1]:8765/v1/session").is_err());
        assert!(connect_loopback(&[], Duration::from_secs(1)).is_err());
    }

    #[test]
    fn order_loopback_addrs_prefers_ipv4_before_ipv6() {
        let v6: SocketAddr = "[::1]:8765".parse().unwrap();
        let v4: SocketAddr = "127.0.0.1:8765".parse().unwrap();
        let mut addrs = vec![v6, v4];
        order_loopback_addrs(&mut addrs);
        assert_eq!(addrs, vec![v4, v6]);
    }

    #[test]
    fn localhost_connects_to_ipv4_only_brain() {
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let url = format!("ws://localhost:{port}/v1/session");
        if !("localhost", port).to_socket_addrs().unwrap().any(|a| a.is_ipv4()) {
            return;
        }
        let server = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            ws.send(Message::text("ok")).unwrap();
            let _ = ws.close(None);
        });
        let mut client = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        assert_eq!(
            client.recv(Duration::from_secs(2)).unwrap(),
            Some(Incoming::Text("ok".into()))
        );
        server.join().unwrap();
    }

    #[test]
    fn a_plain_http_answer_names_the_likely_port_owner() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 1024];
            let _ = stream.read(&mut buf);
            let _ = stream.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n");
        });
        let url = format!("ws://127.0.0.1:{port}/v1/session");
        let error = match WsTransport::connect(&url, Duration::from_secs(5)) {
            Ok(_) => panic!("a plain HTTP answer is not a brain"),
            Err(e) => e,
        };
        server.join().unwrap();
        assert!(error.contains("something other than a Freefall brain"), "{error}");
        assert!(error.contains("404"), "{error}");
        assert!(error.contains("--port"), "{error}");
    }

    /// A pipe whose reader thread is replaced by `feed`: what it sends is what
    /// the reader would have handed over.
    fn pipe_fed_by(feed: impl FnOnce(std::sync::mpsc::SyncSender<io::Result<Vec<u8>>>)) -> Pipe {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let tcp = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (tx, rx) = std::sync::mpsc::sync_channel(PIPE_CHUNKS);
        feed(tx);
        Pipe {
            tcp,
            rx,
            buf: Vec::new(),
            pos: 0,
            done: false,
            err: None,
            block_until: None,
        }
    }

    #[test]
    fn a_reader_error_is_never_mistaken_for_a_timeout() {
        // A read timeout from the socket itself must end the session, not be
        // taken by `recv` as "nothing yet" and waited on forever.
        for kind in [ErrorKind::TimedOut, ErrorKind::WouldBlock, ErrorKind::Interrupted] {
            let mut pipe = pipe_fed_by(|tx| tx.send(Err(io::Error::from(kind))).unwrap());
            pipe.wait(Duration::from_millis(100));
            let e = pipe.read(&mut [0u8; 8]).unwrap_err();
            assert_eq!(e.kind(), ErrorKind::Other, "{kind:?}");
            assert!(e.to_string().starts_with("brain socket reader:"), "{e}");
        }
        // Any other kind is kept, so tungstenite still reads a reset after a
        // close as the connection closing.
        let mut pipe = pipe_fed_by(|tx| tx.send(Err(io::Error::from(ErrorKind::ConnectionReset))).unwrap());
        pipe.wait(Duration::from_millis(100));
        let e = pipe.read(&mut [0u8; 8]).unwrap_err();
        assert_eq!(e.kind(), ErrorKind::ConnectionReset);
        assert!(e.to_string().starts_with("brain socket reader:"), "{e}");
    }

    #[test]
    fn a_reader_that_stops_without_a_word_is_an_error_not_a_clean_end() {
        let mut pipe = pipe_fed_by(drop);
        let e = pipe.read(&mut [0u8; 8]).unwrap_err();
        assert!(e.to_string().contains("brain socket reader"), "{e}");
        let mut waited = pipe_fed_by(drop);
        waited.wait(Duration::from_millis(100));
        assert!(waited.read(&mut [0u8; 8]).is_err());
    }

    #[test]
    fn a_clean_end_of_stream_reads_as_zero_bytes() {
        let mut pipe = pipe_fed_by(|tx| tx.send(Ok(Vec::new())).unwrap());
        pipe.wait(Duration::from_millis(100));
        assert_eq!(pipe.read(&mut [0u8; 8]).unwrap(), 0);
    }

    #[test]
    fn the_reader_queue_is_bounded() {
        // Backpressure: a brain that floods the socket waits on TCP, not on memory.
        let (tx, _rx) = std::sync::mpsc::sync_channel::<io::Result<Vec<u8>>>(PIPE_CHUNKS);
        for _ in 0..PIPE_CHUNKS {
            tx.try_send(Ok(vec![0])).unwrap();
        }
        assert!(tx.try_send(Ok(vec![0])).is_err());
    }

    #[test]
    fn a_huge_timeout_does_not_overflow() {
        assert!(deadline_after(Duration::MAX) > Instant::now());
    }

    #[test]
    fn ws_connect_handles_a_huge_timeout() {
        let (url, brain) = brain(|mut ws| {
            ws.send(Message::text("ok")).unwrap();
            let _ = ws.close(None);
        });
        let mut client = WsTransport::connect(&url, Duration::MAX).unwrap();
        assert_eq!(
            client.recv(Duration::from_secs(2)).unwrap(),
            Some(Incoming::Text("ok".into()))
        );
        drop(client);
        brain.join().unwrap();
    }

    /// A brain on a loopback port that runs `serve` on the accepted socket.
    fn brain<F>(serve: F) -> (String, std::thread::JoinHandle<()>)
    where
        F: FnOnce(WebSocket<TcpStream>) + Send + 'static,
    {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}{SESSION_PATH}", listener.local_addr().unwrap());
        let handle = std::thread::spawn(move || {
            let (s, _) = listener.accept().unwrap();
            serve(tungstenite::accept(s).unwrap());
        });
        (url, handle)
    }

    #[test]
    fn ws_never_polls_with_a_socket_read_timeout() {
        // On Windows a blocking recv that hits SO_RCVTIMEO leaves the socket in an
        // indeterminate state; it later failed with WSA_IO_PENDING (os error 997).
        let (url, brain) = brain(|mut ws| {
            ws.send(Message::text("hello")).unwrap();
            let _ = ws.read();
        });
        let mut t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        assert_eq!(t.socket_read_timeout(), None);
        assert_eq!(
            t.recv(Duration::from_secs(5)).unwrap(),
            Some(Incoming::Text("hello".into()))
        );
        assert_eq!(t.recv(Duration::from_millis(20)).unwrap(), None);
        assert_eq!(t.socket_read_timeout(), None);
        drop(t);
        brain.join().unwrap();
    }

    #[test]
    fn ws_messages_survive_many_short_timeouts() {
        // Halfway, the brain waits until the client has timed out on an empty
        // socket at least once (a signal, with a 10 s guard), so the timeouts
        // this test is about always happen; the 30 ms pauses alone could all
        // pass unseen while a busy runner kept the client off the CPU.
        let (timed_out_tx, timed_out_rx) = std::sync::mpsc::channel::<()>();
        let (url, brain) = brain(move |mut ws| {
            for n in 0..200 {
                ws.send(Message::text(format!("m{n}"))).unwrap();
                if n % 50 == 0 {
                    std::thread::sleep(Duration::from_millis(30));
                }
                if n == 100 {
                    let _ = timed_out_rx.recv_timeout(Duration::from_secs(10));
                }
            }
            ws.send(Message::binary(vec![9u8; 200_000])).unwrap();
            // Echo what the client sends, then close.
            let echo = ws.read().unwrap();
            ws.send(echo).unwrap();
            ws.close(None).unwrap();
            while ws.read().is_ok() {}
        });
        let mut t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        let mut texts = Vec::new();
        let mut binary = None;
        let mut timeouts = 0;
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while binary.is_none() && std::time::Instant::now() < deadline {
            match t.recv(Duration::from_millis(1)).unwrap() {
                Some(Incoming::Text(s)) => texts.push(s),
                Some(Incoming::Binary(b)) => binary = Some(b),
                Some(Incoming::Closed) => panic!("closed early"),
                None => {
                    timeouts += 1;
                    let _ = timed_out_tx.send(());
                }
            }
        }
        assert_eq!(texts, (0..200).map(|n| format!("m{n}")).collect::<Vec<_>>());
        assert_eq!(binary.unwrap().len(), 200_000);
        assert!(timeouts > 0, "short timeouts happened in between");
        t.send_text("ping me".into()).unwrap();
        assert_eq!(
            t.recv(Duration::from_secs(5)).unwrap(),
            Some(Incoming::Text("ping me".into()))
        );
        assert_eq!(t.recv(Duration::from_secs(5)).unwrap(), Some(Incoming::Closed));
        drop(t);
        brain.join().unwrap();
    }

    #[test]
    fn ws_timeout_waits_about_as_long_as_asked() {
        let (url, brain) = brain(|mut ws| {
            std::thread::sleep(Duration::from_millis(1000));
            ws.send(Message::text("late")).unwrap();
            let _ = ws.read();
        });
        let mut t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        let start = std::time::Instant::now();
        assert_eq!(t.recv(Duration::from_millis(100)).unwrap(), None);
        let waited = start.elapsed();
        // The message comes 1 s in: the wide upper bound leaves room for a
        // busy CI runner and still shows recv returned at its own timeout.
        assert!(
            waited >= Duration::from_millis(90) && waited < Duration::from_millis(800),
            "{waited:?}"
        );
        // Woken by the message, not by the end of the timeout.
        let start = std::time::Instant::now();
        assert_eq!(
            t.recv(Duration::from_secs(10)).unwrap(),
            Some(Incoming::Text("late".into()))
        );
        assert!(start.elapsed() < Duration::from_secs(5));
        drop(t);
        brain.join().unwrap();
    }

    #[test]
    fn ws_a_zero_timeout_still_reads_what_the_brain_already_sent() {
        // Like the old SO_RCVTIMEO path (at least 1 ms), recv(ZERO) gives the
        // socket a moment: a message the brain has sent is not left behind.
        const N: usize = 200;
        let (ack_tx, ack_rx) = std::sync::mpsc::channel();
        let (go_tx, go_rx) = std::sync::mpsc::channel::<()>();
        let (url, brain) = brain(move |mut ws| {
            for i in 0..N {
                go_rx.recv().unwrap();
                ws.send(Message::text(format!("m{i}"))).unwrap();
                ack_tx.send(()).unwrap();
            }
            let _ = ws.close(None);
            while ws.read().is_ok() {}
        });
        let mut t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        let mut missed = 0;
        for i in 0..N {
            go_tx.send(()).unwrap();
            ack_rx.recv().unwrap();
            std::thread::sleep(Duration::from_micros(200));
            match t.recv(Duration::ZERO).unwrap() {
                Some(Incoming::Text(m)) => assert_eq!(m, format!("m{i}")),
                None => {
                    missed += 1;
                    let late = t.recv(Duration::from_secs(5)).unwrap();
                    assert_eq!(late, Some(Incoming::Text(format!("m{i}"))));
                }
                other => panic!("{other:?}"),
            }
        }
        // A loaded runner can deschedule either thread past the 1 ms moment, so
        // a few late reads are allowed (each was still read, in order, above).
        // A recv(ZERO) that never waits leaves many more behind.
        assert!(missed <= N / 20, "recv(ZERO) left {missed} of {N} sent messages behind");
        drop(t);
        brain.join().unwrap();
    }

    #[test]
    fn ws_brain_that_goes_away_reads_as_closed_or_error() {
        let (url, brain) = brain(drop);
        let mut t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        brain.join().unwrap();
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        loop {
            match t.recv(Duration::from_millis(50)) {
                Ok(Some(Incoming::Closed)) | Err(_) => break,
                Ok(other) => assert!(std::time::Instant::now() < deadline, "still {other:?}"),
            }
        }
    }
}
