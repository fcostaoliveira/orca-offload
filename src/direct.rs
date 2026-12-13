//! One authenticated, receiver-initiated TCP connection for a paired upload.
//! The control RPC carries an address and port; only its reply contains a key.
use super::*;
use aes_gcm::{aead::AeadInPlace, Aes256Gcm, KeyInit, Nonce, Tag};
use std::io::Write;
use std::net::{IpAddr, Shutdown, SocketAddr, TcpListener, TcpStream, ToSocketAddrs, UdpSocket};
use std::os::fd::AsRawFd;

const FRAME: usize = BLOCK * 8;
const CONNECT: Duration = Duration::from_secs(3);
const IO_TIMEOUT: Duration = Duration::from_secs(15);

fn endpoint(value: &str) -> Result<(String, u16)> {
    let (scheme, rest) = value.split_once("://").context("missing endpoint scheme")?;
    let default = match scheme {
        "ws" | "http" => 80,
        "wss" | "https" => 443,
        _ => bail!("unsupported endpoint scheme"),
    };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    ensure!(
        !authority.is_empty() && !authority.contains('@'),
        "invalid endpoint authority"
    );
    let (host, port) = if let Some(bracket) = authority.strip_prefix('[') {
        let (host, suffix) = bracket.split_once(']').context("invalid IPv6 endpoint")?;
        host.parse::<std::net::Ipv6Addr>()?;
        (
            host,
            if suffix.is_empty() {
                None
            } else {
                Some(suffix.strip_prefix(':').context("invalid endpoint port")?)
            },
        )
    } else {
        ensure!(
            !authority.contains(['[', ']']) && authority.matches(':').count() <= 1,
            "invalid endpoint host"
        );
        authority
            .split_once(':')
            .map_or((authority, None), |(h, p)| (h, Some(p)))
    };
    ensure!(
        !host.is_empty()
            && host.len() <= 253
            && !host.chars().any(|c| c.is_control() || c.is_whitespace()),
        "invalid endpoint host"
    );
    Ok((
        host.to_owned(),
        port.map(str::parse).transpose()?.unwrap_or(default),
    ))
}

fn listener(c: &Value) -> Result<TcpListener> {
    let inventory = orca(&["environment", "list"])?;
    let dest = list(&inventory, "environments")?
        .iter()
        .find(|e| e["id"] == c["orca_environment"])
        .context("saved endpoint unavailable")?;
    let endpoints = list(dest, "endpoints")?;
    let saved = endpoints
        .iter()
        .find(|e| !dest["preferredEndpointId"].is_null() && e["id"] == dest["preferredEndpointId"])
        .or_else(|| endpoints.iter().find(|e| e["kind"] == "websocket"))
        .context("no saved websocket endpoint")?;
    let (host, port) = endpoint(string(saved, "endpoint")?)?;
    let addresses = if let Ok(ip) = host.parse::<IpAddr>() {
        vec![SocketAddr::new(ip, port)]
    } else {
        let (tx, rx) = mpsc::channel();
        std::thread::Builder::new().spawn(move || {
            let _ = tx.send(
                (host.as_str(), port)
                    .to_socket_addrs()
                    .map(|a| a.collect::<Vec<_>>()),
            );
        })?;
        rx.recv_timeout(Duration::from_secs(1))
            .context("endpoint lookup timed out")??
    };
    for peer in addresses {
        // UDP connect selects the kernel route without sending a datagram.
        let route = UdpSocket::bind(if peer.is_ipv4() {
            "0.0.0.0:0"
        } else {
            "[::]:0"
        })?;
        if route.connect(peer).is_err() {
            continue;
        }
        let mut local = route.local_addr()?;
        ensure!(!local.ip().is_unspecified(), "no routed source address");
        local.set_port(0);
        let listener = TcpListener::bind(local)?;
        ensure!(
            listener.local_addr()?.port() > 1023,
            "no unprivileged source port"
        );
        listener.set_nonblocking(true)?;
        return Ok(listener);
    }
    bail!("no route to the saved endpoint")
}

fn key(reply: &Value) -> Result<Aes256Gcm> {
    let hex = reply["key"]
        .as_str()
        .context("missing direct key")?
        .as_bytes();
    ensure!(hex.len() == 64, "invalid direct key");
    let mut raw = [0; 32];
    for (out, pair) in raw.iter_mut().zip(hex.as_chunks::<2>().0) {
        let digit = |c: u8| match c {
            b'0'..=b'9' => Ok(c - b'0'),
            b'a'..=b'f' => Ok(c - b'a' + 10),
            _ => bail!("invalid direct key"),
        };
        *out = digit(pair[0])? * 16 + digit(pair[1])?;
    }
    Ok(Aes256Gcm::new((&raw).into()))
}

struct Session<'a> {
    cipher: Aes256Gcm,
    uid: &'a str,
    attempt: &'a str,
    size: u64,
    challenge: [u8; 32],
}
struct Candidate {
    stream: TcpStream,
    challenge: [u8; 32],
    proof: [u8; 16],
    filled: usize,
    expires: Instant,
}

impl Candidate {
    fn new(mut stream: TcpStream, random: &mut File) -> io::Result<Self> {
        // BSD sockets can inherit O_NONBLOCK from the listening descriptor.
        // The authenticated transfer uses blocking reads and socket timeouts.
        stream.set_nonblocking(false)?;
        stream.set_read_timeout(Some(Duration::from_millis(100)))?;
        stream.set_write_timeout(Some(Duration::from_millis(250)))?;
        let mut challenge = [0; 32];
        random.read_exact(&mut challenge)?;
        stream.write_all(&challenge)?;
        Ok(Self {
            stream,
            challenge,
            proof: [0; 16],
            filled: 0,
            expires: Instant::now() + Duration::from_millis(500),
        })
    }
}
impl Session<'_> {
    fn aad(&self, kind: &str, offset: u64) -> Vec<u8> {
        let mut aad = format!(
            "orca-offload-pull/2:{}:{}:{}:{kind}:{offset}:",
            self.uid, self.attempt, self.size
        )
        .into_bytes();
        aad.extend_from_slice(&self.challenge);
        aad
    }
    fn nonce(direction: u32, seq: u64) -> Nonce<aes_gcm::aead::consts::U12> {
        let mut nonce = [0u8; 12];
        nonce[..4].copy_from_slice(&direction.to_be_bytes());
        nonce[4..].copy_from_slice(&seq.to_be_bytes());
        nonce.into()
    }
    fn verify(&self, kind: &str, seq: u64, offset: u64, tag: &[u8; 16]) -> Result<()> {
        self.cipher
            .decrypt_in_place_detached(
                &Self::nonce(1, seq),
                &self.aad(kind, offset),
                &mut [],
                Tag::from_slice(tag),
            )
            .map_err(|_| anyhow::anyhow!("invalid direct peer proof or acknowledgement"))
    }
    fn send(
        &self,
        stream: &mut TcpStream,
        kind: &str,
        seq: u64,
        offset: u64,
        bytes: &mut [u8],
    ) -> Result<()> {
        let tag = self
            .cipher
            .encrypt_in_place_detached(&Self::nonce(0, seq), &self.aad(kind, offset), bytes)
            .map_err(|_| anyhow::anyhow!("could not encrypt direct frame"))?;
        stream.write_all(bytes)?;
        stream.write_all(&tag)?;
        Ok(())
    }
    fn accept(&mut self, listener: &TcpListener) -> Result<TcpStream> {
        let deadline = Instant::now() + CONNECT;
        let mut random = File::open("/dev/urandom")?;
        let mut peers: Vec<Candidate> = Vec::new();
        let readable = |fd| libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        while Instant::now() < deadline {
            peers.retain(|p| p.expires > Instant::now());
            let mut fds = Vec::with_capacity(peers.len() + 1);
            fds.push(readable(if peers.len() < 16 {
                listener.as_raw_fd()
            } else {
                -1
            }));
            fds.extend(peers.iter().map(|p| readable(p.stream.as_raw_fd())));
            let until = peers.iter().fold(deadline, |end, p| end.min(p.expires));
            let ms = until.saturating_duration_since(Instant::now()).as_millis() as i32;
            // All descriptors stay owned and open throughout poll.
            if unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, ms.max(1)) } < 0 {
                let error = io::Error::last_os_error();
                if error.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(error.into());
            }
            for i in (0..peers.len()).rev() {
                if fds[i + 1].revents == 0 {
                    continue;
                }
                let p = &mut peers[i];
                if let Ok(n) = p.stream.read(&mut p.proof[p.filled..]) {
                    if n > 0 {
                        p.filled += n;
                        if p.filled < p.proof.len() {
                            continue;
                        }
                        self.challenge = p.challenge;
                        if self.verify("proof", 0, 0, &p.proof).is_ok() {
                            let stream = peers.swap_remove(i).stream;
                            stream.set_read_timeout(Some(IO_TIMEOUT))?;
                            stream.set_write_timeout(Some(IO_TIMEOUT))?;
                            stream.set_nodelay(true)?;
                            return Ok(stream);
                        }
                    }
                }
                peers.swap_remove(i);
            }
            if fds[0].revents != 0 {
                match listener.accept() {
                    Ok((stream, _)) => {
                        if let Ok(peer) = Candidate::new(stream, &mut random) {
                            peers.push(peer);
                        }
                    }
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
                    Err(e) => return Err(e.into()),
                }
            }
        }
        bail!("destination did not authenticate on the routed address")
    }
    fn transfer(
        &mut self,
        listener: TcpListener,
        file: &File,
        confirm: &mut impl FnMut(u64),
    ) -> Result<()> {
        let mut stream = self.accept(&listener)?;
        drop(listener);
        let mut offset = 0;
        let mut seq = 1;
        let mut buf = vec![0; FRAME.min(self.size as usize)];
        let mut tag = [0; 16];
        while offset < self.size {
            let n = (self.size - offset).min(FRAME as u64) as usize;
            file.read_exact_at(&mut buf[..n], offset)?;
            self.send(&mut stream, "data", seq, offset, &mut buf[..n])?;
            offset += n as u64;
            stream.read_exact(&mut tag)?;
            self.verify("ack", seq, offset, &tag)?;
            confirm(offset);
            seq += 1;
        }
        self.send(&mut stream, "finish", seq, offset, &mut [])?;
        stream.shutdown(Shutdown::Write)?;
        stream.read_exact(&mut tag)?;
        self.verify("done", seq, offset, &tag)
    }
}

/// Return the durable prefix and whether the direct stream completed. A lost
/// start reply still requires cancellation before a chunk writer may proceed.
pub(super) fn upload(
    c: &Value,
    uid: &str,
    file: &File,
    size: u64,
    confirm: &mut impl FnMut(u64),
) -> Result<(u64, bool)> {
    let listener = match listener(c) {
        Ok(listener) => listener,
        Err(_) => {
            eprintln!("Direct upload unavailable: could not bind the routed address. Continuing over Orca.");
            return Ok((0, false));
        }
    };
    let address = listener.local_addr()?;
    let attempt = id();
    let mut acknowledged = 0;
    let result = (|| {
        let reply = request(
            c,
            json!({"op":"pull","id":uid,"attempt":attempt,"host":address.ip().to_string(),"port":address.port()}),
        )?;
        let mut session = Session {
            cipher: key(&reply)?,
            uid,
            attempt: &attempt,
            size,
            challenge: [0; 32],
        };
        session.transfer(listener, file, &mut |n| {
            acknowledged = n;
            confirm(n);
        })
    })();
    if result.is_ok() {
        return Ok((size, true));
    }
    let stopped = rpc_idempotent(c, json!({"op":"cancelPull","id":uid,"attempt":attempt}))
        .context("Could not confirm the direct writer stopped")?;
    let prefix = stopped["confirmed"]
        .as_u64()
        .context("missing confirmed direct prefix")?;
    ensure!(
        prefix >= acknowledged
            && prefix <= size
            && (prefix == size || prefix.is_multiple_of(BLOCK as u64)),
        "invalid confirmed direct prefix"
    );
    confirm(prefix);
    eprintln!("Direct upload interrupted. Continuing over Orca from {prefix} bytes.");
    Ok((prefix, false))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn endpoint_extracts_only_the_routed_authority() {
        assert_eq!(
            endpoint("wss://[::1]:4122/path").unwrap(),
            ("::1".into(), 4122)
        );
        assert_eq!(endpoint("ws://host/path?x").unwrap(), ("host".into(), 80));
        for value in [
            "file:///tmp/x",
            "ws://user@host:12",
            "wss://[::1]x",
            "ws://host:0x11",
        ] {
            assert!(endpoint(value).is_err());
        }
    }
    #[test]
    fn accepted_socket_inheriting_nonblocking_mode_is_reset() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let _client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (stream, _) = listener.accept().unwrap();
        // Force BSD inheritance on every runner, including Linux.
        stream.set_nonblocking(true).unwrap();
        let peer = Candidate::new(stream, &mut File::open("/dev/urandom").unwrap()).unwrap();
        let flags = unsafe { libc::fcntl(peer.stream.as_raw_fd(), libc::F_GETFL) };
        assert!(flags >= 0);
        assert_eq!(flags & libc::O_NONBLOCK, 0);
    }

    #[test]
    fn only_a_peer_proving_the_current_challenge_receives_data() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let addr = listener.local_addr().unwrap();
        let session = || Session {
            cipher: Aes256Gcm::new((&[7u8; 32]).into()),
            uid: "test",
            attempt: "attempt",
            size: 1,
            challenge: [0; 32],
        };
        // Queue silent connections before the valid peer. Their independent
        // timeouts together would exceed the authentication deadline.
        let _silent: Vec<_> = (0..7).map(|_| TcpStream::connect(addr).unwrap()).collect();
        let mut first = TcpStream::connect(addr).unwrap();
        let mut second = TcpStream::connect(addr).unwrap();
        let server = std::thread::spawn(move || {
            let mut socket = session().accept(&listener).unwrap();
            socket.write_all(b"X").unwrap();
        });
        let mut challenge = [0; 32];
        first.read_exact(&mut challenge).unwrap();
        first.write_all(&[0; 16]).unwrap();
        assert_eq!(first.read(&mut [0; 1]).unwrap(), 0);

        let mut peer = session();
        second.read_exact(&mut peer.challenge).unwrap();
        std::thread::sleep(Duration::from_millis(30));
        assert_ne!(peer.challenge, challenge);
        let tag = peer
            .cipher
            .encrypt_in_place_detached(&Session::nonce(1, 0), &peer.aad("proof", 0), &mut [])
            .unwrap();
        second.write_all(&tag).unwrap();
        let mut bytes = [0; 1];
        second.read_exact(&mut bytes).unwrap();
        assert_eq!(bytes, *b"X");
        server.join().unwrap();
    }
    #[test]
    fn authenticated_records_bind_direction_sequence_attempt_and_position() {
        let mut s = Session {
            cipher: Aes256Gcm::new((&[7u8; 32]).into()),
            uid: "uid",
            attempt: "first",
            size: 9,
            challenge: [13; 32],
        };
        let tag = s
            .cipher
            .encrypt_in_place_detached(&Session::nonce(1, 3), &s.aad("ack", 9), &mut [])
            .unwrap();
        s.verify("ack", 3, 9, tag.as_ref()).unwrap();
        assert!(s.verify("ack", 4, 9, tag.as_ref()).is_err());
        assert!(s.verify("ack", 3, 8, tag.as_ref()).is_err());
        assert!(s.verify("done", 3, 9, tag.as_ref()).is_err());
        s.attempt = "second";
        assert!(s.verify("ack", 3, 9, tag.as_ref()).is_err());
        assert_ne!(Session::nonce(0, 3), Session::nonce(1, 3));
    }
}
