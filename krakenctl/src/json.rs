// krakenctl — sortie standard (JSON à forme fixe ou arbre texte)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée du format de sortie de liquidctl 1.16.0 (cli.py : _dev_status_obj
// et imprimante d'arbre), Copyright Jonas Malaco et contributeurs,
// GPL-3.0-or-later. Voir LICENSE.
//
// Pas de serde : la forme est fixe (une liste d'un device, cinq capteurs au
// maximum), l'échappement JSON est fait à la main et testé.

use crate::proto::Status;

/// Un capteur à afficher, dans l'ordre de liquidctl.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    pub key: &'static str,
    pub value: String,
    pub unit: &'static str,
}

/// Nombre au format JSON : entier si la valeur l'est, sinon 1 décimale
/// (la température du firmware est de toute façon au dixième près).
pub fn format_number(v: f32) -> String {
    if !v.is_finite() {
        return "0".to_string();
    }
    if (v - v.round()).abs() < 0.05 {
        format!("{}", v.round() as i64)
    } else {
        format!("{:.1}", v)
    }
}

/// Capteurs effectivement lus. Un champ `None` est OMIS : on n'invente jamais
/// de zéro (kraken.py:914-920 en déduit un message d'erreur explicite).
pub fn status_entries(status: &Status) -> Vec<Entry> {
    let mut out = Vec::new();
    if let Some(t) = status.liquid_temp {
        out.push(Entry {
            key: "Liquid temperature",
            value: format!("{:.1}", t),
            unit: "°C",
        });
    }
    if let Some(v) = status.pump_speed {
        out.push(Entry {
            key: "Pump speed",
            value: v.to_string(),
            unit: "rpm",
        });
    }
    if let Some(v) = status.pump_duty {
        out.push(Entry {
            key: "Pump duty",
            value: format_number(v),
            unit: "%",
        });
    }
    if let Some(v) = status.fan_speed {
        out.push(Entry {
            key: "Fan speed",
            value: v.to_string(),
            unit: "rpm",
        });
    }
    if let Some(v) = status.fan_duty {
        out.push(Entry {
            key: "Fan duty",
            value: format_number(v),
            unit: "%",
        });
    }
    out
}

/// Échappement d'une chaîne JSON (guillemets, antislash, caractères de
/// contrôle) — les descriptions de devices sont sans surprise, mais on reste
/// correct.
pub fn escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

/// Statut en JSON, forme réelle de `liquidctl status --json` (liste d'objets
/// device → `status` = liste de `{key, value, unit}`), sur une seule ligne.
pub fn json_status(address: &str, description: &str, entries: &[Entry]) -> String {
    let mut out = String::from("[{\"bus\":\"hid\",\"address\":\"");
    out.push_str(&escape(address));
    out.push_str("\",\"description\":\"");
    out.push_str(&escape(description));
    out.push_str("\",\"status\":[");
    for (i, e) in entries.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        out.push_str("{\"key\":\"");
        out.push_str(&escape(e.key));
        out.push_str("\",\"value\":");
        out.push_str(&e.value);
        out.push_str(",\"unit\":\"");
        out.push_str(&escape(e.unit));
        out.push_str("\"}");
    }
    out.push_str("]}]");
    out
}

/// Statut en arbre texte (repli accepté par le parseur tolérant de kraken.py).
pub fn text_status(description: &str, entries: &[Entry]) -> String {
    let mut out = String::new();
    out.push_str(description);
    out.push('\n');
    let last = entries.len().saturating_sub(1);
    for (i, e) in entries.iter().enumerate() {
        let branch = if i == last { "└──" } else { "├──" };
        out.push_str(&format!(
            "{} {:<22} {:>8}  {}\n",
            branch, e.key, e.value, e.unit
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn full_status() -> Status {
        Status {
            liquid_temp: Some(35.2),
            pump_speed: Some(2117),
            pump_duty: Some(60.0),
            fan_speed: Some(780),
            fan_duty: Some(40.0),
        }
    }

    #[test]
    fn json_matches_the_liquidctl_documented_shape() {
        let json = json_status(
            "/dev/hidraw0",
            "NZXT Kraken Z (Z53, Z63 or Z73)",
            &status_entries(&full_status()),
        );
        assert_eq!(
            json,
            "[{\"bus\":\"hid\",\"address\":\"/dev/hidraw0\",\
             \"description\":\"NZXT Kraken Z (Z53, Z63 or Z73)\",\
             \"status\":[\
             {\"key\":\"Liquid temperature\",\"value\":35.2,\"unit\":\"°C\"},\
             {\"key\":\"Pump speed\",\"value\":2117,\"unit\":\"rpm\"},\
             {\"key\":\"Pump duty\",\"value\":60,\"unit\":\"%\"},\
             {\"key\":\"Fan speed\",\"value\":780,\"unit\":\"rpm\"},\
             {\"key\":\"Fan duty\",\"value\":40,\"unit\":\"%\"}]}]"
        );
    }

    #[test]
    fn json_is_single_line() {
        let json = json_status("x", "y", &status_entries(&full_status()));
        assert!(!json.contains('\n'));
    }

    #[test]
    fn missing_values_are_omitted_never_zeroed() {
        let status = Status {
            liquid_temp: None,
            pump_speed: Some(2117),
            pump_duty: None,
            fan_speed: None,
            fan_duty: None,
        };
        let entries = status_entries(&status);
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].key, "Pump speed");
        let json = json_status("/dev/hidraw0", "desc", &entries);
        assert!(json.contains("Pump speed"));
        assert!(!json.contains("Liquid temperature"));
        assert!(!json.contains("Fan speed"));
    }

    #[test]
    fn hwmon_duty_is_rounded_to_one_decimal() {
        assert_eq!(format_number(153.0 * 100.0 / 255.0), "60");
        assert_eq!(format_number(100.0 * 100.0 / 255.0), "39.2");
        assert_eq!(format_number(0.0), "0");
    }

    #[test]
    fn temperature_always_has_one_decimal() {
        let status = Status {
            liquid_temp: Some(35.0),
            ..Status::default()
        };
        assert_eq!(status_entries(&status)[0].value, "35.0");
    }

    #[test]
    fn escape_handles_quotes_and_control_chars() {
        assert_eq!(escape("a\"b\\c"), "a\\\"b\\\\c");
        assert_eq!(escape("a\nb"), "a\\nb");
        assert_eq!(escape("\u{1}"), "\\u0001");
        assert_eq!(escape("°C"), "°C");
    }

    #[test]
    fn text_output_is_parsable_tree() {
        let text = text_status("NZXT Kraken Z (Z53, Z63 or Z73)", &status_entries(&full_status()));
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(lines.len(), 6);
        assert_eq!(lines[0], "NZXT Kraken Z (Z53, Z63 or Z73)");
        assert!(lines[1].starts_with("├── Liquid temperature"));
        assert!(lines[1].contains("35.2"));
        assert!(lines[1].contains("°C"));
        assert!(lines[5].starts_with("└── Fan duty"));
    }

    #[test]
    fn empty_status_produces_empty_text_and_json_status_array() {
        let entries = status_entries(&Status::default());
        assert!(entries.is_empty());
        let json = json_status("/dev/hidraw0", "desc", &entries);
        assert!(json.ends_with("\"status\":[]}]"));
    }
}
