//! The client end of the core's video socket (agent_nexus/desktop_video.py): a WebSocket on this computer, no more than
//! that needs.
use std::io::{BufRead, BufReader, Error, ErrorKind, Read, Result, Write};
use std::net::{Ipv4Addr, TcpStream};
use std::time::Duration;

const TEXT: u8 = 1;
const BINARY: u8 = 2;
const CLOSE: u8 = 8;
const PING: u8 = 9;
const PONG: u8 = 10;
/// more than any picture
const LONGEST: u64 = 64 << 20;

pub struct Incoming { stream: BufReader<TcpStream>, answers: Outgoing }
pub struct Outgoing { stream: TcpStream }

fn wrong(what: &str) -> Error { Error::new(ErrorKind::InvalidData, what) }

/// ``path`` with its query, on 127.0.0.1.
pub fn connect(port: u16, path: &str) -> Result<(Incoming, Outgoing)> {
    let mut stream = TcpStream::connect_timeout(&(Ipv4Addr::LOCALHOST, port).into(), Duration::from_secs(3))?;
    stream.set_nodelay(true)?;
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;
    write!(stream, "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\
        Sec-WebSocket-Key: YW54LXBpY3R1cmUtMDAwMQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")?;
    let mut reader = BufReader::with_capacity(256 << 10, stream.try_clone()?);
    let mut line = String::new();
    reader.by_ref().take(8192).read_line(&mut line)?;
    if line.split(' ').nth(1) != Some("101") { return Err(wrong("the core refused the video socket")); }
    while line.trim_end() != "" {
        line.clear();
        if reader.by_ref().take(8192).read_line(&mut line)? == 0 { return Err(ErrorKind::UnexpectedEof.into()); }
    }
    stream.set_read_timeout(None)?;
    Ok((Incoming { stream: reader, answers: Outgoing { stream: stream.try_clone()? } }, Outgoing { stream }))
}

impl Incoming {
    /// The next binary message. An error when the socket is closed.
    pub fn next(&mut self) -> Result<Vec<u8>> {
        let mut message = Vec::new();
        let mut binary = false;
        loop {
            let mut head = [0; 2];
            self.stream.read_exact(&mut head)?;
            let (last, kind) = (head[0] & 0x80 != 0, head[0] & 15);
            let mut length = u64::from(head[1] & 0x7f);
            if length >= 126 {
                let mut long = [0; 8];
                self.stream.read_exact(&mut long[if length == 126 { 6 } else { 0 }..])?;
                length = u64::from_be_bytes(long);
            }
            if length + message.len() as u64 > LONGEST || head[1] & 0x80 != 0 { return Err(wrong("not a message of the core")); }
            let from = message.len();
            message.resize(from + length as usize, 0);
            self.stream.read_exact(&mut message[from..])?;
            if kind >= CLOSE {
                match kind {
                    CLOSE => return Err(ErrorKind::ConnectionAborted.into()),
                    PING => self.answers.send(PONG, &message[from..])?,
                    _ => {}
                }
                message.truncate(from);
                continue;
            }
            if kind != 0 { binary = kind == BINARY; }
            if last {
                if binary { return Ok(message); }
                message.clear();
            }
        }
    }
}

impl Outgoing {
    pub fn text(&mut self, text: &str) -> Result<()> { self.send(TEXT, text.as_bytes()) }

    fn send(&mut self, kind: u8, data: &[u8]) -> Result<()> {
        // a client masks what it sends; with zeros it stays as it is
        let mut out = vec![0x80 | kind];
        match data.len() {
            short @ 0..126 => out.push(0x80 | short as u8),
            long => { out.push(0x80 | 126); out.extend(u16::try_from(long).map_err(|_| wrong("too long"))?.to_be_bytes()); }
        }
        out.extend([0; 4]);
        out.extend(data);
        self.stream.write_all(&out)
    }

    /// Ends the reading side's wait too.
    pub fn close(&self) { let _ = self.stream.shutdown(std::net::Shutdown::Both); }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn messages_come_whole_and_pings_are_answered() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let core = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut asked = Vec::new();
            while !asked.ends_with(b"\r\n\r\n") { let mut byte = [0]; stream.read_exact(&mut byte).unwrap(); asked.push(byte[0]); }
            stream.write_all(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n").unwrap();
            let mut long = vec![0x82, 127];
            long.extend(70_000u64.to_be_bytes());
            long.extend(vec![7; 70_000]);
            stream.write_all(&[&[0x81, 2, b'h', b'i', 0x89, 1, b'p', 0x02, 1, 1, 0x80, 1, 2], &long[..], &[0x88, 0]].concat()).unwrap();
            let mut answer = [0; 7 + 9];
            stream.read_exact(&mut answer).unwrap();
            (String::from_utf8(asked).unwrap(), answer)
        });
        let (mut incoming, mut outgoing) = connect(port, "/desktop/video?sid=a").unwrap();
        assert_eq!(incoming.next().unwrap(), [1, 2], "text is passed over, two parts are one message");
        assert_eq!(incoming.next().unwrap().len(), 70_000);
        assert!(incoming.next().is_err());
        outgoing.text("abc").unwrap();
        let (asked, answer) = core.join().unwrap();
        assert!(asked.starts_with("GET /desktop/video?sid=a HTTP/1.1\r\n") && asked.contains(&format!("Host: 127.0.0.1:{port}\r\n")));
        assert_eq!(answer, *b"\x8a\x81\0\0\0\0p\x81\x83\0\0\0\0abc");
    }

    #[test]
    fn a_refused_socket_is_an_error() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let _ = stream.read(&mut [0; 1024]);
            let _ = stream.write_all(b"HTTP/1.1 403 Forbidden\r\n\r\n");
        });
        assert!(connect(port, "/").is_err());
    }
}
