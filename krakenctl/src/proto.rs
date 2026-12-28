// krakenctl — protocole HID des NZXT Kraken Z (Z53/Z63/Z73)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/kraken3.py, driver/usb.py),
// Copyright Tom Frey, Jonas Malaco, Shady Nawara et contributeurs,
// distribué sous GPL-3.0-or-later. Voir LICENSE.
//
// Ce module est PUR : aucun accès au matériel, aucune horloge, aucun I/O.
// Il ne contient que des constructeurs de trames (64 octets, complétées par
// des zéros) et des parseurs de réponses — c'est ce qui permet de les tester
// sans périphérique (voir les tests en bas de fichier et `--self-test`).

/// Longueur d'un rapport HID du Kraken Z (lecture ET écriture).
pub const REPORT_LEN: usize = 64;
/// Nombre maximal de tentatives de lecture avant d'abandonner
/// (`_MAX_READ_ATTEMPTS` dans kraken3.py).
pub const MAX_READ_ATTEMPTS: usize = 12;

// ── Commandes (octet 0 = code de commande) ───────────────────────────
/// Réglage de l'intervalle de rafraîchissement du firmware (1 = 0,5 s).
pub const INIT_UPDATE_INTERVAL: &[u8] = &[0x70, 0x02, 0x01, 0xB8, 0x01];
/// Initialisation du device (après chaque boot à froid).
pub const INIT_DEVICE: &[u8] = &[0x70, 0x01];
/// Version du firmware → réponse préfixée `11 01`, version = msg[0x11..0x13].
pub const FIRMWARE_INFO: &[u8] = &[0x10, 0x01];
/// État de l'écran LCD → réponse préfixée `31 01`, luminosité/orientation.
pub const LCD_INFO: &[u8] = &[0x30, 0x01];
/// État de l'éclairage → réponse préfixée `21 03`, nb de canaux = msg[14].
pub const LED_INFO: &[u8] = &[0x20, 0x03];
/// Statut (température liquide, pompe, ventilateurs) → réponse `75 01`.
pub const STATUS_REPORT: &[u8] = &[0x74, 0x01];

/// Préfixe d'une réponse attendue.
pub type Prefix = [u8; 2];

pub const PFX_FIRMWARE: Prefix = [0x11, 0x01];
pub const PFX_LCD_INFO: Prefix = [0x31, 0x01];
pub const PFX_LED_INFO: Prefix = [0x21, 0x03];
pub const PFX_STATUS: Prefix = [0x75, 0x01];
pub const PFX_DELETE_BUCKET: Prefix = [0x33, 0x02];

/// Trame de 64 octets complétée par des zéros (comme `KrakenX3._write`).
pub fn frame(parts: &[u8]) -> [u8; REPORT_LEN] {
    let mut out = [0u8; REPORT_LEN];
    let n = parts.len().min(REPORT_LEN);
    out[..n].copy_from_slice(&parts[..n]);
    out
}

// ── Constructeurs de trames ───────────────────────────────────────────

/// Luminosité (0..=100) en conservant l'orientation courante (indice 0..=3).
pub fn lcd_brightness_frame(brightness: u8, orientation: u8) -> [u8; REPORT_LEN] {
    frame(&[0x30, 0x02, 0x01, brightness, 0x00, 0x00, 0x01, orientation])
}

/// Orientation (indice 0..=3 → 0/90/180/270°) en conservant la luminosité.
pub fn lcd_orientation_frame(brightness: u8, orientation: u8) -> [u8; REPORT_LEN] {
    frame(&[0x30, 0x02, 0x01, brightness, 0x00, 0x00, 0x01, orientation])
}

/// Bascule sur le mode « liquid » (température affichée par le firmware).
pub fn liquid_mode_frame() -> [u8; REPORT_LEN] {
    frame(&[0x38, 0x01, 0x02, 0x00])
}

/// Bascule sur le bucket `index` (mode image, 0x04).
pub fn switch_bucket_frame(index: u8) -> [u8; REPORT_LEN] {
    frame(&[0x38, 0x01, 0x04, index])
}

/// Suppression d'un bucket.
pub fn delete_bucket_frame(index: u8) -> [u8; REPORT_LEN] {
    frame(&[0x32, 0x02, index])
}

/// Interrogation d'un bucket (16 buckets : index 0..=15).
pub fn query_bucket_frame(index: u8) -> [u8; REPORT_LEN] {
    frame(&[0x30, 0x04, index])
}

/// Préparation d'un bucket : plage [start, end[, adresse et taille (en Kio).
pub fn setup_bucket_frame(start: u8, end: u8, address: u16, size: u16) -> [u8; REPORT_LEN] {
    frame(&[
        0x32,
        0x01,
        start,
        end,
        (address & 0xFF) as u8,
        (address >> 8) as u8,
        (size & 0xFF) as u8,
        (size >> 8) as u8,
        0x01,
    ])
}

/// Ouverture du transfert (réponse `37 03`).
pub fn prepare_transfer_frame() -> [u8; REPORT_LEN] {
    frame(&[0x36, 0x03])
}

/// Début du transfert sur le bucket `index`.
pub fn start_transfer_frame(index: u8) -> [u8; REPORT_LEN] {
    frame(&[0x36, 0x01, index])
}

/// Fin du transfert (écriture seule, sans réponse).
pub fn end_transfer_frame() -> [u8; REPORT_LEN] {
    frame(&[0x36, 0x02])
}

/// En-tête de 20 octets précédant les données sur l'endpoint bulk 0x02 :
/// 12 octets magiques, 4 octets de type (0x02 = image fixe, 0x01 = GIF),
/// puis la longueur des données en u32 little-endian.
pub fn bulk_header(kind: u8, data_len: u32) -> [u8; 20] {
    let len = data_len.to_le_bytes();
    [
        0x12, 0xFA, 0x01, 0xE8, 0xAB, 0xCD, 0xEF, 0x98, 0x76, 0x54, 0x32, 0x10, kind, 0x00, 0x00,
        0x00, len[0], len[1], len[2], len[3],
    ]
}

/// Nombre de blocs de 1024 o annoncé au device : `ceil((20 + len) / 1024)`.
/// Vaut 401 pour une image 320×320 (409 600 o de pixels).
pub fn transfer_block_count(data_len: usize) -> u16 {
    let total = 20 + data_len;
    ((total + 1023) / 1024) as u16
}

// ── Parseurs de réponses ──────────────────────────────────────────────

/// Vrai si la trame commence par le préfixe attendu (code de commande + 1).
pub fn matches(msg: &[u8], prefix: Prefix) -> bool {
    msg.len() >= 2 && msg[0] == prefix[0] && msg[1] == prefix[1]
}

/// État de l'écran LCD (`31 01`) : luminosité (0..=100) et orientation
/// (0 = 0°, 1 = 90°, 2 = 180°, 3 = 270°).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LcdInfo {
    pub brightness: u8,
    pub orientation: u8,
}

pub fn parse_lcd_info(msg: &[u8]) -> Option<LcdInfo> {
    if !matches(msg, PFX_LCD_INFO) || msg.len() <= 0x1A {
        return None;
    }
    Some(LcdInfo {
        brightness: msg[0x18],
        orientation: msg[0x1A],
    })
}

/// Version du firmware (`11 01`) : octets msg[0x11], msg[0x12], msg[0x13].
pub fn parse_firmware(msg: &[u8]) -> Option<[u8; 3]> {
    if !matches(msg, PFX_FIRMWARE) || msg.len() <= 0x13 {
        return None;
    }
    Some([msg[0x11], msg[0x12], msg[0x13]])
}

/// Nombre de canaux d'éclairage (`21 03`) : msg[14] doit valoir 1.
pub fn parse_led_channel_count(msg: &[u8]) -> Option<u8> {
    if !matches(msg, PFX_LED_INFO) || msg.len() <= 14 {
        return None;
    }
    Some(msg[14])
}

/// Résultat booléen d'une commande (`msg[14] == 0x01`).
pub fn parse_ack(msg: &[u8]) -> bool {
    msg.len() > 14 && msg[14] == 0x01
}

/// Statut du refroidissement. Chaque champ est `Option` : une valeur absente
/// n'est JAMAIS remplacée par zéro (voir BxRGB ballistix/kraken.py:914-920).
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct Status {
    pub liquid_temp: Option<f32>,
    pub pump_speed: Option<u32>,
    pub pump_duty: Option<f32>,
    pub fan_speed: Option<u32>,
    pub fan_duty: Option<f32>,
}

impl Status {
    pub fn is_empty(&self) -> bool {
        self.liquid_temp.is_none()
            && self.pump_speed.is_none()
            && self.pump_duty.is_none()
            && self.fan_speed.is_none()
            && self.fan_duty.is_none()
    }
}

/// Statut lu directement dans le device (`74 01` → réponse `75 01`).
///
/// Offsets (kraken3.py:734-747) :
/// - température  = msg[15] + msg[16]/10 °C ; `[0xFF, 0xFF]` = défaut
///   firmware (6553,5 °C) → valeur REFUSÉE (champ `None`) ;
/// - pompe tr/min = msg[18]<<8 | msg[17] ; duty = msg[19] ;
/// - ventilo tr/min = msg[24]<<8 | msg[23] ; duty = msg[25].
pub fn parse_status(msg: &[u8]) -> Option<Status> {
    if msg.len() <= 25 {
        return None;
    }
    if !matches(msg, PFX_STATUS) {
        return None;
    }
    let temp = if msg[15] == 0xFF && msg[16] == 0xFF {
        None
    } else {
        Some(msg[15] as f32 + msg[16] as f32 / 10.0)
    };
    Some(Status {
        liquid_temp: temp,
        pump_speed: Some(((msg[18] as u32) << 8) | msg[17] as u32),
        pump_duty: Some(msg[19] as f32),
        fan_speed: Some(((msg[24] as u32) << 8) | msg[23] as u32),
        fan_duty: Some(msg[25] as f32),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Trame de statut réaliste (température 35,2 °C, pompe 2117 rpm à 60 %,
    /// ventilateur 780 rpm à 40 %).
    pub fn status_frame_fixture() -> [u8; REPORT_LEN] {
        let mut m = [0u8; REPORT_LEN];
        m[0] = 0x75;
        m[1] = 0x01;
        m[15] = 35;
        m[16] = 2;
        // 2117 = 0x0845 → low 0x45, high 0x08
        m[17] = 0x45;
        m[18] = 0x08;
        m[19] = 60;
        // 780 = 0x030C → low 0x0C, high 0x03
        m[23] = 0x0C;
        m[24] = 0x03;
        m[25] = 40;
        m
    }

    #[test]
    fn frames_are_64_bytes_zero_padded() {
        let f = frame(&[0x70, 0x01]);
        assert_eq!(f.len(), REPORT_LEN);
        assert_eq!(&f[..2], &[0x70, 0x01]);
        assert!(f[2..].iter().all(|&b| b == 0));
        assert_eq!(&INIT_UPDATE_INTERVAL, &[0x70, 0x02, 0x01, 0xB8, 0x01]);
    }

    #[test]
    fn lcd_frames_match_liquidctl() {
        // kraken3.py:820 et :827
        let b = lcd_brightness_frame(75, 2);
        assert_eq!(&b[..8], &[0x30, 0x02, 0x01, 75, 0x00, 0x00, 0x01, 0x02]);
        assert!(b[8..].iter().all(|&x| x == 0));
        let o = lcd_orientation_frame(50, 3);
        assert_eq!(&o[..8], &[0x30, 0x02, 0x01, 50, 0x00, 0x00, 0x01, 3]);
    }

    #[test]
    fn setup_bucket_frame_is_little_endian() {
        // 401 = 0x0191, adresse 0x0102
        let f = setup_bucket_frame(3, 4, 0x0102, 401);
        assert_eq!(
            &f[..9],
            &[0x32, 0x01, 3, 4, 0x02, 0x01, 0x91, 0x01, 0x01]
        );
    }

    #[test]
    fn bucket_transfer_frames_match_liquidctl() {
        assert_eq!(&prepare_transfer_frame()[..2], &[0x36, 0x03]);
        assert_eq!(&start_transfer_frame(7)[..3], &[0x36, 0x01, 7]);
        assert_eq!(&end_transfer_frame()[..2], &[0x36, 0x02]);
        assert_eq!(&liquid_mode_frame()[..4], &[0x38, 0x01, 0x02, 0x00]);
        assert_eq!(&switch_bucket_frame(5)[..4], &[0x38, 0x01, 0x04, 5]);
        assert_eq!(&delete_bucket_frame(15)[..3], &[0x32, 0x02, 15]);
        assert_eq!(&query_bucket_frame(9)[..3], &[0x30, 0x04, 9]);
    }

    #[test]
    fn bulk_header_layout() {
        let h = bulk_header(0x02, 409_600);
        assert_eq!(
            &h[..12],
            &[0x12, 0xFA, 0x01, 0xE8, 0xAB, 0xCD, 0xEF, 0x98, 0x76, 0x54, 0x32, 0x10]
        );
        assert_eq!(&h[12..16], &[0x02, 0x00, 0x00, 0x00]);
        assert_eq!(&h[16..20], &409_600u32.to_le_bytes());
        assert_eq!(h.len(), 20);
    }

    #[test]
    fn transfer_block_count_is_401_for_z53_image() {
        assert_eq!(transfer_block_count(320 * 320 * 4), 401);
        // 20 (en-tête) + n octets, arrondi au bloc de 1024 supérieur.
        assert_eq!(transfer_block_count(0), 1); // 20 o → 1 bloc
        assert_eq!(transfer_block_count(1003), 1); // 1023 o → 1 bloc
        assert_eq!(transfer_block_count(1004), 1); // 1024 o → 1 bloc
        assert_eq!(transfer_block_count(1005), 2); // 1025 o → 2 blocs
    }

    #[test]
    fn parse_status_reads_documented_offsets() {
        let s = parse_status(&status_frame_fixture()).expect("trame valide");
        assert_eq!(s.liquid_temp, Some(35.2));
        assert_eq!(s.pump_speed, Some(2117));
        assert_eq!(s.pump_duty, Some(60.0));
        assert_eq!(s.fan_speed, Some(780));
        assert_eq!(s.fan_duty, Some(40.0));
        assert!(!s.is_empty());
    }

    #[test]
    fn parse_status_refuses_firmware_fault_temperature() {
        let mut m = status_frame_fixture();
        m[15] = 0xFF;
        m[16] = 0xFF;
        let s = parse_status(&m).expect("trame valide");
        assert_eq!(s.liquid_temp, None, "6553,5 °C = défaut firmware, refusé");
        assert_eq!(s.pump_speed, Some(2117), "les autres champs restent lus");
        assert_eq!(s.fan_speed, Some(780));
    }

    #[test]
    fn parse_status_zero_is_a_value() {
        let mut m = status_frame_fixture();
        m[23] = 0;
        m[24] = 0;
        let s = parse_status(&m).unwrap();
        assert_eq!(s.fan_speed, Some(0));
    }

    #[test]
    fn parse_status_rejects_wrong_prefix_or_short_frame() {
        let mut m = status_frame_fixture();
        m[0] = 0x74;
        assert!(parse_status(&m).is_none());
        assert!(parse_status(&[0x75, 0x01]).is_none());
        assert!(parse_status(&[]).is_none());
    }

    #[test]
    fn parse_lcd_info_uses_0x18_and_0x1a() {
        let mut m = [0u8; REPORT_LEN];
        m[0] = 0x31;
        m[1] = 0x01;
        m[0x18] = 65;
        m[0x1A] = 3;
        assert_eq!(
            parse_lcd_info(&m),
            Some(LcdInfo {
                brightness: 65,
                orientation: 3
            })
        );
        m[0] = 0x30;
        assert_eq!(parse_lcd_info(&m), None);
    }

    #[test]
    fn parse_firmware_uses_0x11_to_0x13() {
        let mut m = [0u8; REPORT_LEN];
        m[0] = 0x11;
        m[1] = 0x01;
        m[0x11] = 2;
        m[0x12] = 10;
        m[0x13] = 0;
        assert_eq!(parse_firmware(&m), Some([2, 10, 0]));
    }

    #[test]
    fn parse_led_channel_count_is_msg14() {
        let mut m = [0u8; REPORT_LEN];
        m[0] = 0x21;
        m[1] = 0x03;
        m[14] = 1;
        assert_eq!(parse_led_channel_count(&m), Some(1));
        m[14] = 0;
        assert_eq!(parse_led_channel_count(&m), Some(0));
    }

    #[test]
    fn parse_ack_is_msg14_equal_one() {
        let mut m = [0u8; REPORT_LEN];
        m[14] = 1;
        assert!(parse_ack(&m));
        m[14] = 0x9;
        assert!(!parse_ack(&m));
        assert!(!parse_ack(&[0u8; 14]));
    }
}
