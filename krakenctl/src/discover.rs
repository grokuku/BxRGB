// krakenctl — découverte des NZXT Kraken Z via sysfs (/sys/class/hidraw)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/kraken3.py : _MATCHES, driver/usb.py),
// Copyright Tom Frey, Jonas Malaco, Shady Nawara et contributeurs,
// GPL-3.0-or-later. Voir LICENSE.

use std::path::{Path, PathBuf};

/// Racine sysfs (injectable pour les tests).
pub const SYSFS_ROOT: &str = "/sys";

/// Caractéristiques d'un modèle pris en charge (table `_MATCHES` de kraken3.py).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DeviceSpec {
    pub description: &'static str,
    pub lcd_resolution: (u32, u32),
    pub bulk_buffer_size: usize,
}

/// Seul le Kraken Z53/Z63/Z73 (1e71:3008) est pleinement pris en charge : même
/// protocole HID, même transfert bulk, même packing RGBX. Les autres variantes
/// de la famille (2023/2024, résolutions 640/240, packing rgb16) ne sont pas
/// répliquées — voir README (« Limites »).
pub const SUPPORTED_DEVICES: &[(u16, u16, DeviceSpec)] = &[(
    0x1E71,
    0x3008,
    DeviceSpec {
        description: "NZXT Kraken Z (Z53, Z63 or Z73)",
        lcd_resolution: (320, 320),
        bulk_buffer_size: 512,
    },
)];

pub fn spec_for(vid: u16, pid: u16) -> Option<&'static DeviceSpec> {
    SUPPORTED_DEVICES
        .iter()
        .find(|(v, p, _)| *v == vid && *p == pid)
        .map(|(_, _, spec)| spec)
}

/// Périphérique utilisable par krakenctl.
#[derive(Debug, Clone)]
pub struct Device {
    /// Nœud de périphérique, ex. `/dev/hidraw0`.
    pub hidraw: String,
    /// Nom sysfs, ex. `hidraw0`.
    pub node: String,
    pub vid: u16,
    pub pid: u16,
    /// `HID_NAME` du device (ex. « NZXT Kraken Z (Z53, Z63 or Z73) »).
    pub name: String,
    /// Numéro de série (`HID_UNIQ`, à défaut `serial` du device USB).
    pub serial: String,
    pub busnum: u32,
    pub devnum: u32,
    pub spec: &'static DeviceSpec,
}

// ── Analyseurs purs ────────────────────────────────────────────────────

/// Extrait (vid, pid) d'une ligne `HID_ID=0003:00001E71:00003008`.
pub fn parse_hid_id(value: &str) -> Option<(u16, u16)> {
    let mut parts = value.trim().split(':');
    let _bus = parts.next()?;
    let vid = parts.next()?;
    let pid = parts.next()?;
    let vid = u32::from_str_radix(vid.trim(), 16).ok()?;
    let pid = u32::from_str_radix(pid.trim(), 16).ok()?;
    if vid > 0xFFFF || pid > 0xFFFF {
        return None;
    }
    Some((vid as u16, pid as u16))
}

/// Valeur d'une clé dans un fichier `uevent` (`CLE=valeur`).
pub fn uevent_value<'a>(text: &'a str, key: &str) -> Option<&'a str> {
    text.lines()
        .find_map(|line| line.strip_prefix(key)?.strip_prefix('='))
        .map(|v| v.trim())
}

/// Sous-ensemble des informations dont nous avons besoin dans un `uevent`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct UeventInfo {
    pub name: String,
    pub serial: String,
    pub vid: u16,
    pub pid: u16,
}

pub fn parse_hidraw_uevent(text: &str) -> Option<UeventInfo> {
    let (vid, pid) = parse_hid_id(uevent_value(text, "HID_ID")?)?;
    Some(UeventInfo {
        name: uevent_value(text, "HID_NAME").unwrap_or_default().to_string(),
        serial: uevent_value(text, "HID_UNIQ").unwrap_or_default().to_string(),
        vid,
        pid,
    })
}

/// Filtre `--match` : sous-chaîne insensible à la casse sur la description
/// (comme `liquidctl --match`), ou sur le nom sysfs du device.
pub fn matches_filter(spec: &DeviceSpec, name: &str, filter: Option<&str>) -> bool {
    match filter {
        None => true,
        Some(f) => {
            let needle = f.to_lowercase();
            spec.description.to_lowercase().contains(&needle)
                || name.to_lowercase().contains(&needle)
        }
    }
}

/// Ligne `list` (format `liquidctl list` attendu par kraken.py:kraken_detect).
pub fn list_line(index: usize, spec: &DeviceSpec) -> String {
    format!("Device #{}: {}", index, spec.description)
}

// ── sysfs ───────────────────────────────────────────────────────────────

fn read_to_string(path: &Path) -> Option<String> {
    std::fs::read_to_string(path).ok()
}

fn read_u32(path: &Path) -> Option<u32> {
    read_to_string(path)?.trim().parse().ok()
}

/// Remonte du nœud HID jusqu'au répertoire du device USB (celui qui porte
/// `idVendor`) : /sys/devices/.../usb1/1-4/1-4:1.0/0003:1E71:3008.0001.
/// Le point de départ (`/sys/class/hidraw/hidrawN/device`) est un lien
/// symbolique : il doit être résolu avant de remonter l'arborescence.
fn usb_device_dir(start: &Path) -> Option<PathBuf> {
    let resolved = std::fs::canonicalize(start).ok()?;
    let mut cur = Some(resolved.as_path());
    for _ in 0..8 {
        let dir = cur?;
        if dir.join("idVendor").is_file() {
            return Some(dir.to_path_buf());
        }
        cur = dir.parent();
    }
    None
}

/// Résultat d'une énumération : les devices retenus et, pour le diagnostic,
/// les nœuds hidraw présents mais écartés (raison lisible).
pub struct Scan {
    pub devices: Vec<Device>,
    /// Ex. « hidraw0: 1e71:300c non pris en charge ».
    pub skipped: Vec<String>,
}

/// Énumère les hidraw pris en charge sous `sysroot` (par défaut /sys).
pub fn enumerate_in(sysroot: &Path) -> Vec<Device> {
    scan(sysroot).devices
}

/// Comme [`enumerate_in`], mais signale sur stderr les nœuds hidraw présents
/// mais non retenus. Sans cela, « aucun Kraken » est indiscernable de « pas
/// de support du tout » : un PID voisin (1e71:300c, 2023/2024) ou un hidraw
/// sans `HID_ID` reste invisible.
pub fn enumerate_reporting_in(sysroot: &Path) -> Vec<Device> {
    let result = scan(sysroot);
    for note in &result.skipped {
        eprintln!("krakenctl: {}", note);
    }
    result.devices
}

fn scan(sysroot: &Path) -> Scan {
    let class_dir = sysroot.join("class").join("hidraw");
    let entries = match std::fs::read_dir(&class_dir) {
        Ok(e) => e,
        Err(_) => {
            return Scan {
                devices: Vec::new(),
                skipped: Vec::new(),
            }
        }
    };

    let mut names: Vec<String> = entries
        .filter_map(|e| e.ok())
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| n.starts_with("hidraw") && n[6..].chars().all(|c| c.is_ascii_digit()))
        .collect();
    names.sort_by_key(|n| n[6..].parse::<u32>().unwrap_or(u32::MAX));

    let mut out = Vec::new();
    let mut skipped = Vec::new();
    for node in names {
        let dir = class_dir.join(&node);
        let uevent = match read_to_string(&dir.join("device").join("uevent")) {
            Some(t) => t,
            None => {
                skipped.push(format!("{}: uevent introuvable", node));
                continue;
            }
        };
        let info = match parse_hidraw_uevent(&uevent) {
            Some(i) => i,
            None => {
                skipped.push(format!("{}: HID_ID absent ou illisible", node));
                continue;
            }
        };
        let spec = match spec_for(info.vid, info.pid) {
            Some(s) => s,
            None => {
                skipped.push(format!(
                    "{}: {:04x}:{:04x} non pris en charge",
                    node, info.vid, info.pid
                ));
                continue;
            }
        };

        let usb_dir = usb_device_dir(&dir.join("device"));
        let (busnum, devnum) = match &usb_dir {
            Some(d) => (
                read_u32(&d.join("busnum")).unwrap_or(0),
                read_u32(&d.join("devnum")).unwrap_or(0),
            ),
            None => (0, 0),
        };
        // HID_UNIQ est vide sur certains firmwares : repli sur le serial USB.
        let serial = if info.serial.is_empty() {
            usb_dir
                .as_ref()
                .and_then(|d| read_to_string(&d.join("serial")))
                .map(|s| s.trim().to_string())
                .unwrap_or_default()
        } else {
            info.serial.clone()
        };

        out.push(Device {
            hidraw: format!("/dev/{}", node),
            node,
            vid: info.vid,
            pid: info.pid,
            name: info.name,
            serial,
            busnum,
            devnum,
            spec,
        });
    }
    Scan {
        devices: out,
        skipped,
    }
}

/// Énumère les hidraw pris en charge sur le système.
pub fn enumerate() -> Vec<Device> {
    enumerate_in(Path::new(SYSFS_ROOT))
}

/// Variante bavarde de [`enumerate`] (utilisée par `krakenctl list`).
pub fn enumerate_reporting() -> Vec<Device> {
    enumerate_reporting_in(Path::new(SYSFS_ROOT))
}

/// Applique `--device` (nom sysfs ou chemin complet) puis `--match`.
pub fn select(devices: &[Device], device_opt: Option<&str>, filter: Option<&str>) -> Vec<Device> {
    devices
        .iter()
        .filter(|d| match device_opt {
            None => true,
            Some(wanted) => {
                let w = wanted.trim();
                w == d.node || w == d.hidraw || format!("/dev/{}", w) == d.hidraw
            }
        })
        .filter(|d| matches_filter(d.spec, &d.name, filter))
        .cloned()
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    const UEVENT_KRAKEN: &str = "\
DRIVER=hid-generic
HID_ID=0003:00001E71:00003008
HID_NAME=NZXT Kraken Z (Z53, Z63 or Z73)
HID_PHYS=usb-0000:0e:00.3-2.3/input1
HID_UNIQ=1234567890AB
MODALIAS=hid:b0003g0001v00001E71p00003008
";

    #[test]
    fn parse_hid_id_reads_vendor_and_product() {
        assert_eq!(
            parse_hid_id("0003:00001E71:00003008"),
            Some((0x1E71, 0x3008))
        );
        assert_eq!(parse_hid_id("0003:00001e71:0000300c"), Some((0x1E71, 0x300C)));
        assert_eq!(parse_hid_id("n'importe quoi"), None);
        assert_eq!(parse_hid_id("0003:00001E71"), None);
    }

    #[test]
    fn parse_hidraw_uevent_extracts_name_serial_and_ids() {
        let info = parse_hidraw_uevent(UEVENT_KRAKEN).unwrap();
        assert_eq!(info.vid, 0x1E71);
        assert_eq!(info.pid, 0x3008);
        assert_eq!(info.name, "NZXT Kraken Z (Z53, Z63 or Z73)");
        assert_eq!(info.serial, "1234567890AB");
        assert!(parse_hidraw_uevent("HID_NAME=x").is_none());
    }

    #[test]
    fn hid_uniq_may_be_missing() {
        let text = "HID_ID=0003:00001E71:00003008\nHID_NAME=NZXT Kraken Z\nHID_UNIQ=\n";
        let info = parse_hidraw_uevent(text).unwrap();
        assert_eq!(info.serial, "");
    }

    #[test]
    fn only_the_z53_z63_z73_pid_is_supported() {
        assert!(spec_for(0x1E71, 0x3008).is_some());
        assert!(spec_for(0x1E71, 0x300C).is_none());
        assert!(spec_for(0x1E71, 0x2007).is_none());
        let spec = spec_for(0x1E71, 0x3008).unwrap();
        assert_eq!(spec.lcd_resolution, (320, 320));
        assert_eq!(spec.bulk_buffer_size, 512);
        assert_eq!(spec.description, "NZXT Kraken Z (Z53, Z63 or Z73)");
    }

    #[test]
    fn list_line_matches_liquidctl_format() {
        let spec = spec_for(0x1E71, 0x3008).unwrap();
        assert_eq!(
            list_line(0, spec),
            "Device #0: NZXT Kraken Z (Z53, Z63 or Z73)"
        );
    }

    #[test]
    fn match_filter_is_case_insensitive_on_description() {
        let spec = spec_for(0x1E71, 0x3008).unwrap();
        assert!(matches_filter(spec, "", Some("Kraken")));
        assert!(matches_filter(spec, "", Some("kraken z")));
        assert!(!matches_filter(spec, "", Some("Aura")));
        assert!(matches_filter(spec, "", None));
    }

    fn fake_sysroot(label: &str, kraken: bool) -> PathBuf {
        let root = std::env::temp_dir().join(format!(
            "krakenctl-sysfs-{}-{}",
            std::process::id(),
            label
        ));
        let _ = fs::remove_dir_all(&root);
        let hidraw = root.join("class").join("hidraw").join("hidraw3");
        fs::create_dir_all(&hidraw).unwrap();
        let hid_dir = root
            .join("devices")
            .join("pci0000:00")
            .join("usb1")
            .join("1-4")
            .join("1-4:1.0")
            .join("0003:1E71:3008.0001");
        fs::create_dir_all(&hid_dir).unwrap();
        fs::write(
            hid_dir.join("uevent"),
            if kraken {
                UEVENT_KRAKEN
            } else {
                "HID_ID=0003:00000DB0:00001000\nHID_NAME=Other device\n"
            },
        )
        .unwrap();
        let usb_dev = root.join("devices").join("pci0000:00").join("usb1").join("1-4");
        fs::create_dir_all(&usb_dev).unwrap();
        fs::write(usb_dev.join("idVendor"), "1e71\n").unwrap();
        fs::write(usb_dev.join("busnum"), "1\n").unwrap();
        fs::write(usb_dev.join("devnum"), "7\n").unwrap();
        // /sys/class/hidraw/hidraw3/device → répertoire du device HID
        std::os::unix::fs::symlink(&hid_dir, hidraw.join("device")).unwrap();
        root
    }

    #[test]
    fn enumerate_in_reads_sysfs_and_resolves_usb_bus_dev() {
        let root = fake_sysroot("enumerate", true);
        let devs = enumerate_in(&root);
        assert_eq!(devs.len(), 1);
        let d = &devs[0];
        assert_eq!(d.node, "hidraw3");
        assert_eq!(d.hidraw, "/dev/hidraw3");
        assert_eq!(d.vid, 0x1E71);
        assert_eq!(d.pid, 0x3008);
        assert_eq!(d.busnum, 1);
        assert_eq!(d.devnum, 7);
        assert_eq!(d.serial, "1234567890AB");
        assert_eq!(d.spec.bulk_buffer_size, 512);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn enumerate_in_ignores_unsupported_devices() {
        let root = fake_sysroot("unsupported", false);
        assert!(enumerate_in(&root).is_empty());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn unsupported_nodes_are_listed_for_the_diagnostic() {
        // Diagnostic de `krakenctl list` : les hidraw écartés sont nommés
        // (vid:pid en hexadécimal), sinon un PID voisin passe inaperçu.
        let root = fake_sysroot("report", false);
        let result = scan(&root);
        assert!(result.devices.is_empty());
        assert_eq!(
            result.skipped,
            vec!["hidraw3: 0db0:1000 non pris en charge".to_string()]
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn supported_devices_are_not_reported_as_skipped() {
        let root = fake_sysroot("report-empty", true);
        let result = scan(&root);
        assert_eq!(result.devices.len(), 1);
        assert!(result.skipped.is_empty());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn enumerate_in_tolerates_missing_sysfs() {
        assert!(enumerate_in(Path::new("/tmp/krakenctl-pas-de-sysfs")).is_empty());
    }

    #[test]
    fn select_filters_by_device_and_match() {
        let root = fake_sysroot("select", true);
        let devs = enumerate_in(&root);
        assert_eq!(select(&devs, Some("hidraw3"), None).len(), 1);
        assert_eq!(select(&devs, Some("/dev/hidraw3"), None).len(), 1);
        assert_eq!(select(&devs, Some("hidraw0"), None).len(), 0);
        assert_eq!(select(&devs, None, Some("Kraken")).len(), 1);
        assert_eq!(select(&devs, None, Some("Aura")).len(), 0);
        let _ = fs::remove_dir_all(&root);
    }
}
