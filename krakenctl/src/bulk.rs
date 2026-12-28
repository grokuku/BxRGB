// krakenctl — transfert bulk de l'image (endpoint 0x02, libusb via rusb)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/kraken3.py : _bulk_write, et
// driver/usb.py : PyUsbDevice.open/ write), Copyright Jonas Malaco et
// contributeurs, GPL-3.0-or-later. Voir LICENSE.
//
// Comme liquidctl, l'image ne passe PAS par le canal HID : un second handle
// USB est ouvert sur le même device (apparié par numéro de série) et les
// données sont poussées sur l'endpoint bulk OUT 0x02.

use std::time::Duration;

use rusb::{Context, DeviceHandle, UsbContext};

/// Endpoint bulk OUT utilisé par le Kraken Z pour l'image.
pub const BULK_ENDPOINT: u8 = 0x02;
/// Délai maximal d'un transfert bulk (ms), comme liquidctl.
pub const BULK_TIMEOUT_MS: u64 = 5000;

pub struct Bulk {
    handle: DeviceHandle<Context>,
    endpoint: u8,
    interface: u8,
    timeout: Duration,
    trace: bool,
    /// Taille maximale d'un transfert (512 o pour un Z53).
    chunk: usize,
}

impl Bulk {
    /// Ouvre le device USB correspondant et réclame l'interface qui porte
    /// l'endpoint bulk 0x02.
    ///
    /// `serial` est comparé au numéro de série libusb ; à défaut (chaîne vide)
    /// on retombe sur le couple (bus, adresse) lu dans sysfs.
    pub fn open(
        vid: u16,
        pid: u16,
        serial: &str,
        busnum: u32,
        devnum: u32,
        chunk: usize,
        trace: bool,
    ) -> Result<Bulk, String> {
        let context = Context::new().map_err(|e| format!("contexte libusb : {}", e))?;
        let devices = context
            .devices()
            .map_err(|e| format!("énumération libusb : {}", e))?;

        let mut open_error: Option<String> = None;
        for device in devices.iter() {
            let desc = match device.device_descriptor() {
                Ok(d) => d,
                Err(_) => continue,
            };
            if desc.vendor_id() != vid || desc.product_id() != pid {
                continue;
            }
            let handle = match device.open() {
                Ok(h) => h,
                Err(e) => {
                    // Le device peut être ouvert par un autre handle : on note
                    // l'erreur et on poursuit l'énumération.
                    open_error = Some(format!("ouverture USB {:04x}:{:04x} impossible : {}", vid, pid, e));
                    continue;
                }
            };
            let serial_ok = if !serial.is_empty() {
                match handle.read_serial_number_string_ascii(&desc) {
                    Ok(s) => s == serial,
                    Err(_) => false,
                }
            } else {
                device.bus_number() == busnum as u8 && device.address() == devnum as u8
            };
            if !serial_ok {
                continue;
            }

            let (interface, endpoint) = match find_bulk_interface(&device, BULK_ENDPOINT) {
                Some(pair) => pair,
                None => return Err("endpoint bulk 0x02 introuvable".to_string()),
            };

            // Comme PyUsbDevice.open() : si le pilote noyau occupe l'interface,
            // on le détache le temps du transfert.
            if let Err(e) = handle.claim_interface(interface) {
                let _ = handle.detach_kernel_driver(interface);
                handle
                    .claim_interface(interface)
                    .map_err(|e2| format!("claim interface {} : {} / {}", interface, e, e2))?;
            }

            return Ok(Bulk {
                handle,
                endpoint,
                interface,
                timeout: Duration::from_millis(BULK_TIMEOUT_MS),
                trace,
                chunk: chunk.max(1),
            });
        }
        Err(open_error.unwrap_or_else(|| {
            format!(
                "device USB {:04x}:{:04x} introuvable (serial={:?} bus={} dev={})",
                vid, pid, serial, busnum, devnum
            )
        }))
    }

    /// Écrit un bloc (en-tête de 20 o ou fragment de l'image).
    pub fn write_chunk(&self, data: &[u8]) -> Result<(), String> {
        if self.trace {
            eprintln!(
                "[trace] bulk -> {} o ({}…)",
                data.len(),
                crate::hid::hex(&data[..data.len().min(20)])
            );
        }
        let written = self
            .handle
            .write_bulk(self.endpoint, data, self.timeout)
            .map_err(|e| format!("transfert bulk : {}", e))?;
        if written != data.len() {
            return Err(format!(
                "transfert bulk incomplet ({}/{} o)",
                written,
                data.len()
            ));
        }
        Ok(())
    }

    /// Envoie d'abord l'en-tête de 20 octets, puis les données par blocs de
    /// `chunk` octets (512 pour un Kraken Z53) — exactement comme `_send_data`.
    pub fn write_image(&self, header: &[u8; 20], data: &[u8]) -> Result<(), String> {
        self.write_chunk(header)?;
        for part in data.chunks(self.chunk) {
            self.write_chunk(part)?;
        }
        Ok(())
    }
}

impl Drop for Bulk {
    fn drop(&mut self) {
        let _ = self.handle.release_interface(self.interface);
    }
}

/// Cherche dans les descripteurs de configuration l'interface qui expose
/// l'endpoint bulk OUT demandé (`0x02`, direction OUT).
pub fn find_bulk_interface(
    device: &rusb::Device<Context>,
    wanted: u8,
) -> Option<(u8, u8)> {
    let config = device.active_config_descriptor().ok()?;
    for interface in config.interfaces() {
        for descriptor in interface.descriptors() {
            for endpoint in descriptor.endpoint_descriptors() {
                let addr = endpoint.address();
                // 0x80 = direction IN : on ne veut que l'OUT.
                if addr == wanted && (addr & 0x80) == 0 {
                    return Some((descriptor.interface_number(), addr));
                }
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bulk_endpoint_and_timeout_match_liquidctl() {
        assert_eq!(BULK_ENDPOINT, 0x02);
        assert_eq!(BULK_TIMEOUT_MS, 5000);
    }

    #[test]
    fn opening_an_absent_device_reports_an_error_without_panicking() {
        // 0xFFFF n'existe pas : l'énumération doit échouer proprement.
        let res = Bulk::open(0xFFFF, 0xFFFF, "absent", 0, 0, 512, false);
        assert!(res.is_err());
        let msg = res.err().unwrap();
        // Selon l'environnement : device absent, ou libusb indisponible
        // (pas de /dev/bus/usb dans un sandbox non privilégié).
        assert!(
            msg.contains("introuvable") || msg.contains("libusb"),
            "message inattendu : {}",
            msg
        );
    }
}
