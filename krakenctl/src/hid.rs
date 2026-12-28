// krakenctl — accès direct au nœud /dev/hidrawN (rapports HID de 64 octets)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/usb.py : HidapiDevice), Copyright
// Jonas Malaco et contributeurs, GPL-3.0-or-later. Voir LICENSE.
//
// Sémantique reproduite (identique à hidapi/hidraw, cf. usb.py:443-485) :
// - écriture : tampon de 64 octets partant du code de commande (octet 0) ;
// - lecture   : le rapport reçu commence par le code de commande + 1 ;
// - `drain()` : vide les rapports déjà en file (jusqu'à 64 côté noyau) —
//   nécessaire juste après un boot à froid pour ne pas lire de trames périmées ;
// - délai : 5 s par lecture (comme `_DEFAULT_TIMEOUT_MS` de liquidctl).

use std::fs::{File, OpenOptions};
use std::io::{self, ErrorKind, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::time::Instant;

use rustix::event::{poll, PollFd, PollFlags};
use rustix::fs::OFlags;

use crate::proto::{REPORT_LEN, MAX_READ_ATTEMPTS};

/// Délai maximal d'une lecture HID (ms), comme liquidctl.
pub const READ_TIMEOUT_MS: i32 = 5000;
/// Délai maximal d'une écriture HID (ms).
pub const WRITE_TIMEOUT_MS: i32 = 5000;

pub struct Hid {
    file: File,
    trace: bool,
    /// Échéance globale (budget de temps de la commande) : chaque attente est
    /// tronquée au temps restant pour rester sous le timeout de _run_cmd (15 s).
    deadline: Option<Instant>,
}

impl Hid {
    /// Ouvre `/dev/hidrawN` en lecture/écriture non bloquante ; les délais sont
    /// gérés explicitement par `poll()` (comme hidapi avec `timeout_ms`).
    pub fn open(path: &str, trace: bool) -> io::Result<Hid> {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .custom_flags(OFlags::NONBLOCK.bits() as i32)
            .open(path)?;
        Ok(Hid {
            file,
            trace,
            deadline: None,
        })
    }

    /// Fixe l'échéance globale de l'opération.
    pub fn with_deadline(mut self, deadline: Instant) -> Hid {
        self.deadline = Some(deadline);
        self
    }

    /// Délai effectif : le plus court entre la demande et le budget restant.
    fn timeout_for(&self, requested_ms: i32) -> io::Result<i32> {
        match self.deadline {
            None => Ok(requested_ms),
            Some(deadline) => {
                let now = Instant::now();
                if now >= deadline {
                    return Err(io::Error::new(
                        ErrorKind::TimedOut,
                        "budget de temps de la commande épuisé",
                    ));
                }
                let remaining = deadline.duration_since(now).as_millis().min(i32::MAX as u128) as i32;
                Ok(requested_ms.min(remaining.max(1)))
            }
        }
    }

    fn wait(&self, events: PollFlags, timeout_ms: i32) -> io::Result<()> {
        let mut fds = [PollFd::new(&self.file, events)];
        loop {
            match poll(&mut fds, timeout_ms) {
                Ok(0) => {
                    return Err(io::Error::new(
                        ErrorKind::TimedOut,
                        format!("délai HID dépassé ({} ms)", timeout_ms),
                    ))
                }
                Ok(_) => break,
                Err(rustix::io::Errno::INTR) => continue,
                Err(e) => return Err(io::Error::from_raw_os_error(e.raw_os_error())),
            }
        }
        let revents = fds[0].revents();
        // HUP/ERR signale une déconnexion (device débranché) : erreur, sauf si
        // des données restent lisibles (IN) — on les lit alors normalement.
        if revents.intersects(PollFlags::ERR | PollFlags::HUP | PollFlags::NVAL)
            && !revents.contains(PollFlags::IN)
        {
            return Err(io::Error::new(
                ErrorKind::BrokenPipe,
                format!("HID en erreur ({:?})", revents),
            ));
        }
        Ok(())
    }

    /// Vide les rapports en attente (lectures de 1 octet jusqu'à épuisement),
    /// comme `HidapiDevice.clear_enqueued_reports` (usb.py:424-441).
    pub fn drain(&mut self) -> io::Result<usize> {
        let mut buf = [0u8; 1];
        let mut discarded = 0usize;
        loop {
            match self.file.read(&mut buf) {
                Ok(0) => break,
                Ok(_) => discarded += 1,
                Err(ref e) if e.kind() == ErrorKind::WouldBlock => break,
                Err(ref e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) => return Err(e),
            }
        }
        if self.trace && discarded > 0 {
            eprintln!("[trace] {} rapports en attente ignorés", discarded);
        }
        Ok(discarded)
    }

    /// Écrit une trame complète de 64 octets.
    pub fn write_frame(&mut self, frame: &[u8; REPORT_LEN]) -> io::Result<()> {
        if self.trace {
            eprintln!("[trace] -> {}", hex(frame));
        }
        let mut written = 0usize;
        while written < frame.len() {
            match self.file.write(&frame[written..]) {
                Ok(0) => {
                    return Err(io::Error::new(
                        ErrorKind::WriteZero,
                        "écriture HID nulle",
                    ))
                }
                Ok(n) => written += n,
                Err(ref e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(ref e) if e.kind() == ErrorKind::WouldBlock => {
                    let t = self.timeout_for(WRITE_TIMEOUT_MS)?;
                    self.wait(PollFlags::OUT, t)?;
                }
                Err(e) => return Err(e),
            }
        }
        Ok(())
    }

    /// Lit une trame (64 octets, complétée par des zéros si le device en
    /// renvoie moins) avec un délai maximal.
    pub fn read_frame(&mut self, timeout_ms: i32) -> io::Result<[u8; REPORT_LEN]> {
        let t = self.timeout_for(timeout_ms)?;
        self.wait(PollFlags::IN, t)?;
        let mut buf = [0u8; REPORT_LEN];
        loop {
            match self.file.read(&mut buf) {
                Ok(0) => {
                    return Err(io::Error::new(
                        ErrorKind::UnexpectedEof,
                        "lecture HID vide",
                    ))
                }
                Ok(_n) => break,
                Err(ref e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) => return Err(e),
            }
        }
        if self.trace {
            eprintln!("[trace] <- {}", hex(&buf));
        }
        Ok(buf)
    }

    /// Écrit une trame puis lit la réponse (`_write_then_read` de liquidctl).
    pub fn write_then_read(&mut self, frame: &[u8; REPORT_LEN]) -> io::Result<[u8; REPORT_LEN]> {
        self.write_frame(frame)?;
        self.read_frame(READ_TIMEOUT_MS)
    }

    /// Lit jusqu'à obtenir une trame portant le préfixe `prefix`
    /// (`_read_until` : 12 tentatives maximum, les autres trames sont jetées).
    pub fn read_until(&mut self, prefix: [u8; 2]) -> io::Result<[u8; REPORT_LEN]> {
        for _ in 0..MAX_READ_ATTEMPTS {
            let msg = self.read_frame(READ_TIMEOUT_MS)?;
            if crate::proto::matches(&msg, prefix) {
                return Ok(msg);
            }
        }
        Err(io::Error::other(format!(
            "réponse {:02x} {:02x} attendue après {} tentatives",
            prefix[0], prefix[1], MAX_READ_ATTEMPTS
        )))
    }
}

/// Hexdump compact pour `--trace`.
pub fn hex(bytes: &[u8]) -> String {
    let significant = bytes
        .iter()
        .rposition(|&b| b != 0)
        .map(|i| i + 1)
        .unwrap_or(0);
    let mut out = String::with_capacity(significant * 3 + 16);
    for (i, b) in bytes[..significant].iter().enumerate() {
        if i > 0 {
            out.push(' ');
        }
        out.push_str(&format!("{:02x}", b));
    }
    if significant < bytes.len() {
        out.push_str(&format!(" … ({} o)", bytes.len()));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hex_shows_significant_bytes_only() {
        let mut frame = [0u8; REPORT_LEN];
        frame[0] = 0x74;
        frame[1] = 0x01;
        let s = hex(&frame);
        assert!(s.starts_with("74 01"), "{}", s);
        assert!(s.contains(&format!("({} o)", REPORT_LEN)));
    }

    #[test]
    fn hex_of_full_frame_has_no_ellipsis() {
        let frame = [0xFFu8; REPORT_LEN];
        let s = hex(&frame);
        assert!(!s.contains('…'));
        assert_eq!(s.split(' ').count(), REPORT_LEN);
    }

    #[test]
    fn open_of_missing_node_fails_cleanly() {
        let err = Hid::open("/dev/hidraw-inexistant", false).err().unwrap();
        assert_eq!(err.kind(), ErrorKind::NotFound);
    }

    #[test]
    fn read_until_times_out_on_empty_pipe() {
        // Un couple de sockets Unix vides : poll() expire, aucune lecture ne
        // bloque indéfiniment.
        let (reader, _writer) = os_pipe();
        let mut hid = Hid {
            file: reader,
            trace: false,
            deadline: None,
        };
        let err = hid.read_frame(10).unwrap_err();
        assert_eq!(err.kind(), ErrorKind::TimedOut);
    }

    #[test]
    fn read_frame_pads_short_report_and_rejects_eof() {
        let (reader, writer) = os_pipe();
        let mut hid = Hid {
            file: reader,
            trace: false,
            deadline: None,
        };
        let mut w = writer;
        w.write_all(&[0x75, 0x01, 0x00]).unwrap();
        let frame = hid.read_frame(100).unwrap();
        assert_eq!(frame[0], 0x75);
        assert_eq!(frame[1], 0x01);
        assert_eq!(frame.len(), REPORT_LEN);
        assert_eq!(frame[2], 0x00);
        drop(w);
        let err = hid.read_frame(100).unwrap_err();
        assert!(matches!(
            err.kind(),
            ErrorKind::UnexpectedEof | ErrorKind::TimedOut
        ));
    }

    /// Couple de fichiers connectés (socketpair Unix) : non bloquants à la
    /// lecture une fois vide grâce à `poll()`.
    fn os_pipe() -> (File, File) {
        use std::os::fd::OwnedFd;
        let (a, b) = std::os::unix::net::UnixStream::pair().expect("socketpair");
        let ra: OwnedFd = a.into();
        let wb: OwnedFd = b.into();
        (File::from(ra), File::from(wb))
    }
}
