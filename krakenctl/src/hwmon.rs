// krakenctl — lecture du statut via le pilote noyau hwmon (gratuit, sans HID)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/hwmon.py : HwmonDevice, et
// driver/kraken3.py : KrakenZ3._get_status_from_hwmon), Copyright Jonas Malaco
// et contributeurs, GPL-3.0-or-later. Voir LICENSE.
//
// Quand le module noyau `nzxt-kraken3` (liquidtux) est lié, liquidctl lit le
// statut dans /sys/class/hidraw/hidrawN/device/hwmon/hwmonM/ sans ouvrir le
// device : c'est le chemin le moins coûteux, reproduit ici à l'identique.

use std::path::{Path, PathBuf};

use crate::proto::Status;

/// Chemin hwmon associé à un nœud hidraw.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Hwmon {
    pub path: PathBuf,
    pub driver: String,
}

/// Résout le hwmon d'un hidraw sous une racine sysfs donnée.
/// Retourne `None` si aucun hwmon n'est lié, ou s'il y en a plusieurs (cas
/// ambigu : liquidctl refuse aussi de choisir).
pub fn hwmon_from_root(sysroot: &Path, hidraw_name: &str) -> Option<Hwmon> {
    let class_path = sysroot.join("class").join("hidraw").join(hidraw_name);
    let sys_device = class_path.join("device");
    let hwmon_dir = sys_device.join("hwmon");
    if !hwmon_dir.is_dir() {
        return None;
    }
    let mut entries = std::fs::read_dir(&hwmon_dir)
        .ok()?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .collect::<Vec<_>>();
    entries.sort();
    if entries.len() != 1 {
        return None;
    }
    let driver = std::fs::read_link(sys_device.join("driver"))
        .ok()
        .and_then(|p| p.file_name().map(|n| n.to_string_lossy().to_string()))
        .unwrap_or_default();
    Some(Hwmon {
        path: entries.remove(0),
        driver,
    })
}

/// hwmon lié au nœud `/dev/hidrawN`, sur le sysfs réel.
pub fn from_hidraw(hidraw: &str) -> Option<Hwmon> {
    let name = hidraw.strip_prefix("/dev/").unwrap_or(hidraw);
    hwmon_from_root(Path::new(crate::discover::SYSFS_ROOT), name)
}

fn read_int(path: &Path) -> Option<i64> {
    std::fs::read_to_string(path).ok()?.trim().parse().ok()
}

impl Hwmon {
    /// `true` si l'attribut existe (comme `HwmonDevice.has_attribute`).
    pub fn has_attribute(&self, name: &str) -> bool {
        self.path.join(name).is_file()
    }

    /// Statut du refroidissement lu dans hwmon.
    ///
    /// Conversion des unités (kraken3.py:749-756) :
    /// - temp1_input en milli-°C → °C ;
    /// - fan1_input / fan2_input en tr/min (pompe / ventilateur) ;
    /// - pwm1 / pwm2 sur 255 → pourcentage.
    ///
    /// Chaque champ est indépendant : un attribut absent reste `None`, jamais 0.
    pub fn read_status(&self) -> Status {
        let liquid_temp = read_int(&self.path.join("temp1_input")).map(|v| v as f32 / 1000.0);
        let pump_speed = read_int(&self.path.join("fan1_input")).map(|v| v.max(0) as u32);
        let fan_speed = read_int(&self.path.join("fan2_input")).map(|v| v.max(0) as u32);
        let duty = |name: &str| {
            read_int(&self.path.join(name)).map(|v| v as f32 * 100.0 / 255.0)
        };
        let pump_duty = if self.has_attribute("pwm1") {
            duty("pwm1")
        } else {
            None
        };
        let fan_duty = if self.has_attribute("pwm2") {
            duty("pwm2")
        } else {
            None
        };
        Status {
            liquid_temp,
            pump_speed,
            pump_duty,
            fan_speed,
            fan_duty,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn fake_hwmon(name: &str, files: &[(&str, &str)]) -> PathBuf {
        let root = std::env::temp_dir().join(format!(
            "krakenctl-hwmon-{}-{}",
            std::process::id(),
            name
        ));
        let _ = fs::remove_dir_all(&root);
        let hid_dir = root.join("devices").join("usb1").join("1-4:1.0").join("hid.dev");
        let hwmon = hid_dir.join("hwmon").join("hwmon5");
        fs::create_dir_all(&hwmon).unwrap();
        for (file, value) in files {
            fs::write(hwmon.join(file), format!("{}\n", value)).unwrap();
        }
        let node = root.join("class").join("hidraw").join("hidraw2");
        fs::create_dir_all(&node).unwrap();
        // /sys/class/hidraw/hidraw2/device → répertoire du device HID
        std::os::unix::fs::symlink(&hid_dir, node.join("device")).unwrap();
        root
    }

    #[test]
    fn hwmon_is_found_when_the_kernel_driver_is_bound() {
        let root = fake_hwmon(
            "ok",
            &[
                ("temp1_input", "35200"),
                ("fan1_input", "2117"),
                ("fan2_input", "780"),
                ("pwm1", "153"),
                ("pwm2", "102"),
            ],
        );
        let hw = hwmon_from_root(&root, "hidraw2").expect("hwmon présent");
        assert_eq!(hw.path.file_name().unwrap(), "hwmon5");
        let s = hw.read_status();
        assert_eq!(s.liquid_temp, Some(35.2));
        assert_eq!(s.pump_speed, Some(2117));
        assert_eq!(s.fan_speed, Some(780));
        assert!((s.pump_duty.unwrap() - 60.0).abs() < 0.01);
        assert!((s.fan_duty.unwrap() - 40.0).abs() < 0.01);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn missing_attributes_are_absent_not_zero() {
        let root = fake_hwmon("part", &[("temp1_input", "29900")]);
        let hw = hwmon_from_root(&root, "hidraw2").expect("hwmon présent");
        let s = hw.read_status();
        assert_eq!(s.liquid_temp, Some(29.9));
        assert_eq!(s.pump_speed, None);
        assert_eq!(s.fan_speed, None);
        assert_eq!(s.pump_duty, None);
        assert_eq!(s.fan_duty, None);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn no_hwmon_directory_means_no_hwmon() {
        let root = std::env::temp_dir().join(format!("krakenctl-hwmon-{}-none", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let class = root.join("class").join("hidraw");
        fs::create_dir_all(class.join("hidraw7")).unwrap();
        assert!(hwmon_from_root(&root, "hidraw7").is_none());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn several_hwmon_entries_are_ambiguous() {
        let root = fake_hwmon("multi", &[("temp1_input", "30000")]);
        let hid = root.join("devices").join("usb1").join("1-4:1.0").join("hid.dev");
        fs::create_dir_all(hid.join("hwmon").join("hwmon6")).unwrap();
        assert!(hwmon_from_root(&root, "hidraw2").is_none());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn from_hidraw_tolerates_absent_device() {
        assert!(from_hidraw("/dev/hidraw-absent").is_none());
        assert!(from_hidraw("hidraw-absent").is_none());
    }
}
