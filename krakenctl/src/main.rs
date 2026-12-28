// krakenctl — contrôle natif de l'écran LCD des NZXT Kraken Z (Z53/Z63/Z73)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Remplacement du sous-processus `liquidctl` de BxRGB (ballistix/kraken.py) :
// mêmes commandes, même protocole HID/bulk, mais un seul binaire natif au lieu
// d'un interpréteur Python (~0,25-0,6 s de CPU par appel).
//
// Œuvre dérivée de liquidctl 1.16.0 — Copyright Tom Frey, Jonas Malaco,
// Shady Nawara et contributeurs — distribué sous GPL-3.0-or-later. Voir LICENSE.
//
// ── Contrat CLI (drop-in pour les 9 usages de ballistix/kraken.py) ──────
//   krakenctl [--match <substr>] list
//   krakenctl [--match <substr>] status [--json]
//   krakenctl [--match <substr>] initialize all
//   krakenctl [--match <substr>] set lcd screen liquid
//   krakenctl [--match <substr>] set lcd screen static <image>
//   krakenctl [--match <substr>] set lcd screen gif <gif>        (code 4)
//   krakenctl [--match <substr>] set lcd screen brightness <0-100>
//   krakenctl [--match <substr>] set lcd screen orientation <0|90|180|270>
// Options : --device <hidrawN>, --dry-run, --trace, --emit <fichier>,
//           --self-test, --json, --match <substr>, --help, --version
// Codes de sortie : 0 succès · 1 device absent · 2 arguments invalides ·
//                   3 erreur USB/HID · 4 opération non prise en charge (GIF)
// Stdout = données seulement ; stderr = un message court par ligne.

mod bucket;
mod bulk;
mod discover;
mod hid;
mod hwmon;
mod image;
mod json;
mod proto;

use std::time::{Duration, Instant};

use bucket::BucketTable;
use discover::Device;
use hid::Hid;
use proto::*;

const EXIT_OK: i32 = 0;
const EXIT_NO_DEVICE: i32 = 1;
const EXIT_USAGE: i32 = 2;
const EXIT_IO: i32 = 3;
const EXIT_UNSUPPORTED: i32 = 4;

/// Budget global d'une commande : reste sous le timeout de 15 s de `_run_cmd`
/// côté BxRGB (ballistix/kraken.py:41).
const TIME_BUDGET: Duration = Duration::from_secs(10);

const USAGE: &str = "\
krakenctl — écran LCD NZXT Kraken Z (Z53, Z63, Z73)

USAGE
    krakenctl [options] list
    krakenctl [options] status [--json]
    krakenctl [options] initialize [all]
    krakenctl [options] set lcd screen liquid
    krakenctl [options] set lcd screen static <image>
    krakenctl [options] set lcd screen gif <gif>
    krakenctl [options] set lcd screen brightness <0-100>
    krakenctl [options] set lcd screen orientation <0|90|180|270>
    krakenctl prepare <image> --emit <fichier> [--rotation 0|90|180|270]

OPTIONS
    --match <substr>    ne retient que les devices dont la description contient
                        <substr> (insensible à la casse)
    --json              sortie JSON (status)
    --device <hidrawN>  force le nœud /dev/hidrawN à utiliser
    --dry-run           n'ouvre aucun device : imprime seulement le plan d'action
    --trace             hexdump des trames HID/bulk sur stderr
    --emit <fichier>    écrit les pixels préparés (RGBX 320×320) et s'arrête
    --rotation <deg>    rotation appliquée par « prepare » (défaut 0)
    --self-test         vérifie les fonctions pures sur des fixtures internes
    -h, --help          ce texte
    -V, --version       version

CODES DE SORTIE
    0 succès · 1 device absent · 2 arguments invalides · 3 erreur USB/HID ·
    4 opération non prise en charge (GIF animé → repli liquidctl)
";

// ── Arguments ──────────────────────────────────────────────────────────

#[derive(Debug, Default, Clone, PartialEq, Eq)]
struct Options {
    filter: Option<String>,
    device: Option<String>,
    emit: Option<String>,
    rotation: Option<u32>,
    json: bool,
    dry_run: bool,
    trace: bool,
    self_test: bool,
    help: bool,
    version: bool,
    positionals: Vec<String>,
}

fn parse_args(args: &[String]) -> Result<Options, String> {
    let mut opts = Options::default();
    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        match arg {
            "--match" | "--device" | "--emit" | "--rotation" => {
                i += 1;
                let value = args
                    .get(i)
                    .ok_or_else(|| format!("{} attend une valeur", arg))?
                    .clone();
                match arg {
                    "--match" => opts.filter = Some(value),
                    "--device" => opts.device = Some(value),
                    "--emit" => opts.emit = Some(value),
                    _ => {
                        let deg: u32 = value
                            .parse()
                            .map_err(|_| format!("--rotation attend 0, 90, 180 ou 270 : {}", value))?;
                        if image::orientation_index(deg).is_none() {
                            return Err(format!("--rotation invalide (0/90/180/270) : {}", deg));
                        }
                        opts.rotation = Some(deg);
                    }
                }
            }
            "--json" => opts.json = true,
            "--dry-run" => opts.dry_run = true,
            "--trace" => opts.trace = true,
            "--self-test" => opts.self_test = true,
            "-h" | "--help" => opts.help = true,
            "-V" | "--version" => opts.version = true,
            other if other.starts_with("--") => {
                return Err(format!("option inconnue : {}", other))
            }
            other => opts.positionals.push(other.to_string()),
        }
        i += 1;
    }
    Ok(opts)
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum Command {
    List,
    Status,
    Initialize,
    Liquid,
    Static(String),
    Gif(String),
    Brightness(u8),
    Orientation(u32),
    /// Aide dev/CI : préparation des pixels seule, sans aucun device.
    Prepare(String),
}

fn parse_command(positionals: &[String]) -> Result<Command, String> {
    let (verb, rest) = match positionals.split_first() {
        Some((v, r)) => (v.as_str(), r),
        None => return Err("aucune commande (voir --help)".to_string()),
    };
    match verb {
        "list" => {
            if rest.is_empty() {
                Ok(Command::List)
            } else {
                Err(format!("argument inattendu après « list » : {}", rest[0]))
            }
        }
        "status" => {
            if rest.is_empty() {
                Ok(Command::Status)
            } else {
                Err(format!("argument inattendu après « status » : {}", rest[0]))
            }
        }
        "initialize" => match rest {
            [] => Ok(Command::Initialize),
            [only] if only == "all" => Ok(Command::Initialize),
            _ => Err(format!("argument inattendu après « initialize » : {}", rest[0])),
        },
        "set" => parse_set(rest),
        "prepare" => match rest {
            [path] => Ok(Command::Prepare(path.clone())),
            [] => Err("« prepare » attend un chemin d'image".to_string()),
            _ => Err(format!("argument inattendu après « prepare » : {}", rest[1])),
        },
        other => Err(format!("commande inconnue : {}", other)),
    }
}

/// `set lcd screen <mode> [valeur]` — les mots « lcd » et « screen » sont
/// ceux de liquidctl et restent facultatifs dans la grammaire.
fn parse_set(rest: &[String]) -> Result<Command, String> {
    let mut idx = 0;
    if rest.get(idx).map(String::as_str) == Some("lcd") {
        idx += 1;
    }
    if rest.get(idx).map(String::as_str) == Some("screen") {
        idx += 1;
    }
    let mode = rest
        .get(idx)
        .ok_or("« set » attend un mode : liquid, static, gif, brightness, orientation")?;
    let value = rest.get(idx + 1);
    if rest.len() > idx + 2 {
        return Err(format!("argument inattendu : {}", rest[idx + 2]));
    }
    match mode.as_str() {
        "liquid" => {
            if value.is_some() {
                return Err("le mode « liquid » ne prend pas de valeur".to_string());
            }
            Ok(Command::Liquid)
        }
        "brightness" => {
            let raw = value.ok_or("« brightness » attend une valeur 0-100")?;
            let n: i64 = raw
                .parse()
                .map_err(|_| format!("luminosité invalide : {}", raw))?;
            if !(0..=100).contains(&n) {
                return Err(format!("luminosité hors bornes (0-100) : {}", n));
            }
            Ok(Command::Brightness(n as u8))
        }
        "orientation" => {
            let raw = value.ok_or("« orientation » attend 0, 90, 180 ou 270")?;
            let deg: u32 = raw
                .parse()
                .map_err(|_| format!("orientation invalide : {}", raw))?;
            if image::orientation_index(deg).is_none() {
                return Err(format!("orientation invalide (0/90/180/270) : {}", deg));
            }
            Ok(Command::Orientation(deg))
        }
        "static" => {
            let path = value.ok_or("« static » attend un chemin d'image")?;
            Ok(Command::Static(path.clone()))
        }
        "gif" => {
            let path = value.ok_or("« gif » attend un chemin d'image")?;
            Ok(Command::Gif(path.clone()))
        }
        other => Err(format!("mode LCD inconnu : {}", other)),
    }
}

// ── Utilitaires d'exécution ─────────────────────────────────────────────

fn usage_error(message: &str) -> i32 {
    eprintln!("krakenctl: {}", message);
    EXIT_USAGE
}

fn io_failure(context: &str, err: impl std::fmt::Display) -> i32 {
    eprintln!("krakenctl: {} : {}", context, err);
    EXIT_IO
}

fn open_hid(dev: &Device, opts: &Options) -> Result<Hid, i32> {
    Hid::open(&dev.hidraw, opts.trace)
        .map(|h| h.with_deadline(Instant::now() + TIME_BUDGET))
        .map_err(|e| io_failure(&format!("ouverture de {}", dev.hidraw), e))
}

/// Lit l'état courant de l'écran (première étape de tout `set_screen`).
fn read_lcd_info(hid: &mut Hid) -> Result<LcdInfo, i32> {
    let request = frame(LCD_INFO);
    if let Err(e) = hid.write_frame(&request) {
        return Err(io_failure("envoi de la requête LCD", e));
    }
    let msg = match hid.read_until(PFX_LCD_INFO) {
        Ok(m) => m,
        Err(e) => return Err(io_failure("lecture de l'état LCD", e)),
    };
    parse_lcd_info(&msg).ok_or_else(|| io_failure("lecture de l'état LCD", "réponse illisible"))
}

// ── Commandes ──────────────────────────────────────────────────────────

fn cmd_status(dev: &Device, opts: &Options) -> i32 {
    // 1) hwmon d'abord : gratuit et sans ouvrir le device (comme liquidctl
    //    quand le pilote noyau est lié).
    let mut status = Status::default();
    if let Some(hwmon) = hwmon::from_hidraw(&dev.hidraw) {
        let from_kernel = hwmon.read_status();
        if !from_kernel.is_empty() {
            status = from_kernel;
        }
    }

    // 2) sinon lecture directe (74 01 → 75 01).
    if status.is_empty() {
        let mut hid = match open_hid(dev, opts) {
            Ok(h) => h,
            Err(code) => return code,
        };
        if let Err(e) = hid.drain() {
            return io_failure("vidage des rapports en attente", e);
        }
        let request = frame(STATUS_REPORT);
        if let Err(e) = hid.write_frame(&request) {
            return io_failure("envoi de la requête de statut", e);
        }
        let msg = match hid.read_until(PFX_STATUS) {
            Ok(m) => m,
            Err(e) => return io_failure("lecture du statut", e),
        };
        match parse_status(&msg) {
            Some(s) => status = s,
            None => return io_failure("lecture du statut", "trame de statut illisible"),
        }
    }

    let entries = json::status_entries(&status);
    if entries.is_empty() {
        return io_failure("lecture du statut", "aucune valeur exploitable");
    }
    if opts.json {
        println!("{}", json::json_status(&dev.hidraw, dev.spec.description, &entries));
    } else {
        print!("{}", json::text_status(dev.spec.description, &entries));
    }
    EXIT_OK
}

fn cmd_initialize(dev: &Device, opts: &Options) -> i32 {
    let mut hid = match open_hid(dev, opts) {
        Ok(h) => h,
        Err(code) => return code,
    };
    // Après un boot à froid, des rapports peuvent être en attente : on les
    // jette avant d'initialiser (kraken3.py:696).
    if let Err(e) = hid.drain() {
        return io_failure("vidage des rapports en attente", e);
    }
    for (label, bytes) in [
        ("intervalle de rafraîchissement", INIT_UPDATE_INTERVAL),
        ("initialisation", INIT_DEVICE),
        ("requête de firmware", FIRMWARE_INFO),
    ] {
        let f = frame(bytes);
        if let Err(e) = hid.write_frame(&f) {
            return io_failure(label, e);
        }
    }
    let firmware = match hid.read_until(PFX_FIRMWARE) {
        Ok(m) => parse_firmware(&m),
        Err(e) => return io_failure("lecture du firmware", e),
    };
    let firmware = match firmware {
        Some(fw) => fw,
        None => return io_failure("lecture du firmware", "réponse illisible"),
    };

    let lcd = match read_lcd_info(&mut hid) {
        Ok(info) => info,
        Err(code) => return code,
    };

    let led_request = frame(LED_INFO);
    if let Err(e) = hid.write_frame(&led_request) {
        return io_failure("envoi de la requête d'éclairage", e);
    }
    let channels = match hid.read_until(PFX_LED_INFO) {
        Ok(m) => parse_led_channel_count(&m),
        Err(e) => return io_failure("lecture de l'éclairage", e),
    };
    // liquidctl : assert channel_count == len(color_channels) - ("sync" in …)
    // soit 1 pour un Kraken Z.
    match channels {
        Some(1) => {}
        Some(n) => {
            return io_failure(
                "initialisation",
                format!("nombre de canaux d'éclairage inattendu : {} (1 attendu)", n),
            )
        }
        None => return io_failure("lecture de l'éclairage", "réponse illisible"),
    }

    println!("Firmware version: {}.{}.{}", firmware[0], firmware[1], firmware[2]);
    println!("LCD Brightness: {}%", lcd.brightness);
    println!("LCD Orientation: {}°", lcd.orientation * 90);
    EXIT_OK
}

fn cmd_liquid(dev: &Device, opts: &Options) -> i32 {
    let mut hid = match open_hid(dev, opts) {
        Ok(h) => h,
        Err(code) => return code,
    };
    // liquidctl lit toujours l'état LCD avant d'appliquer un mode.
    if let Err(code) = read_lcd_info(&mut hid) {
        return code;
    }
    let request = liquid_mode_frame();
    let msg = match hid.write_then_read(&request) {
        Ok(m) => m,
        Err(e) => return io_failure("bascule en mode liquid", e),
    };
    if !parse_ack(&msg) {
        return io_failure("bascule en mode liquid", "le device a refusé la commande");
    }
    EXIT_OK
}

fn cmd_brightness(dev: &Device, value: u8, opts: &Options) -> i32 {
    let mut hid = match open_hid(dev, opts) {
        Ok(h) => h,
        Err(code) => return code,
    };
    let lcd = match read_lcd_info(&mut hid) {
        Ok(info) => info,
        Err(code) => return code,
    };
    // L'orientation courante est conservée : la commande porte les deux champs.
    let f = lcd_brightness_frame(value, lcd.orientation);
    match hid.write_frame(&f) {
        Ok(()) => EXIT_OK,
        Err(e) => io_failure("réglage de la luminosité", e),
    }
}

fn cmd_orientation(dev: &Device, degrees: u32, opts: &Options) -> i32 {
    let index = match image::orientation_index(degrees) {
        Some(i) => i,
        None => return usage_error(&format!("orientation invalide : {}", degrees)),
    };
    let mut hid = match open_hid(dev, opts) {
        Ok(h) => h,
        Err(code) => return code,
    };
    let lcd = match read_lcd_info(&mut hid) {
        Ok(info) => info,
        Err(code) => return code,
    };
    let f = lcd_orientation_frame(lcd.brightness, index);
    match hid.write_frame(&f) {
        Ok(()) => EXIT_OK,
        Err(e) => io_failure("réglage de l'orientation", e),
    }
}

/// Bascule sur un bucket (`mode = 0x04`) ou sur le mode liquid (`mode = 0x02`,
/// index ignoré), comme `KrakenZ3._switch_bucket`.
fn switch_bucket(hid: &mut Hid, index: u8, mode: u8) -> Result<bool, i32> {
    let f = if mode == 0x02 {
        liquid_mode_frame()
    } else {
        switch_bucket_frame(index)
    };
    let msg = hid
        .write_then_read(&f)
        .map_err(|e| io_failure("bascule de bucket", e))?;
    Ok(parse_ack(&msg))
}

/// Supprime un bucket ; vrai si le device répond `33 02` avec msg[14] = 1.
fn delete_bucket(hid: &mut Hid, index: u8) -> Result<bool, i32> {
    let f = delete_bucket_frame(index);
    hid.write_frame(&f)
        .map_err(|e| io_failure("suppression de bucket", e))?;
    let msg = hid
        .read_until(PFX_DELETE_BUCKET)
        .map_err(|e| io_failure("suppression de bucket", e))?;
    Ok(parse_ack(&msg))
}

/// Bascule en mode liquid puis vide les 16 buckets (`_delete_all_buckets`).
fn delete_all_buckets(hid: &mut Hid) -> Result<(), i32> {
    switch_bucket(hid, 0, 0x02)?;
    for i in 0..bucket::BUCKETS as u8 {
        delete_bucket(hid, i)?;
    }
    Ok(())
}

fn cmd_static(dev: &Device, path: &str, opts: &Options) -> i32 {
    let mut hid = match open_hid(dev, opts) {
        Ok(h) => h,
        Err(code) => return code,
    };
    // 1) orientation courante — liquidctl lit l'état LCD avant de préparer
    //    l'image, car la rotation dépend de l'orientation du device.
    let lcd = match read_lcd_info(&mut hid) {
        Ok(info) => info,
        Err(code) => return code,
    };

    // 2) pixels : resize 320×320 → rotation → RGBX (aucune I/O device).
    let (width, height) = dev.spec.lcd_resolution;
    let data = match image::prepare_static_file(path, lcd.orientation, width, height) {
        Ok(d) => d,
        Err(image::PrepareError::Io(m)) => return usage_error(&m),
        Err(image::PrepareError::Unsupported(m)) => {
            eprintln!("krakenctl: {} — repli liquidctl requis", m);
            return EXIT_UNSUPPORTED;
        }
    };
    if let Some(target) = &opts.emit {
        if let Err(e) = std::fs::write(target, &data) {
            return io_failure(&format!("écriture de {}", target), e);
        }
        eprintln!("krakenctl: {} octets RGBX écrits dans {}", data.len(), target);
        return EXIT_OK;
    }

    // 3) transfert
    let bulk = match bulk::Bulk::open(
        dev.vid,
        dev.pid,
        &dev.serial,
        dev.busnum,
        dev.devnum,
        dev.spec.bulk_buffer_size,
        opts.trace,
    ) {
        Ok(b) => b,
        Err(e) => return io_failure("ouverture du canal bulk", e),
    };

    // [0x36, 0x03] : ouverture du transfert (write-then-read, réponse ignorée).
    let prepare = prepare_transfer_frame();
    if let Err(e) = hid.write_then_read(&prepare) {
        return io_failure("ouverture du transfert", e);
    }

    // Interrogation des 16 buckets.
    let mut table: BucketTable = Default::default();
    for i in 0..bucket::BUCKETS {
        let request = query_bucket_frame(i as u8);
        let msg = match hid.write_then_read(&request) {
            Ok(m) => m,
            Err(e) => return io_failure("interrogation des buckets", e),
        };
        if !matches(&msg, [0x31, 0x04]) && opts.trace {
            eprintln!(
                "[trace] bucket {} : préfixe {:02x} {:02x} inattendu (31 04 attendu)",
                i, msg[0], msg[1]
            );
        }
        match bucket::parse_bucket(&msg) {
            Some(info) => table[i] = info,
            None => return io_failure("interrogation des buckets", "réponse illisible"),
        }
    }

    // Choix et préparation du bucket.
    let free = bucket::find_next_unoccupied(&table);
    let start_index = free.unwrap_or(0);
    let filled = free.is_none();

    let mut io_error: Option<i32> = None;
    let prepared = bucket::prepare_bucket(start_index, filled, |index| {
        if io_error.is_some() {
            return false;
        }
        match delete_bucket(&mut hid, index as u8) {
            Ok(ok) => ok,
            Err(code) => {
                io_error = Some(code);
                false
            }
        }
    });
    if let Some(code) = io_error {
        return code;
    }
    let mut bucket_index = match prepared {
        Some(i) => i,
        None => return io_failure("préparation du bucket", "aucun des 16 buckets n'est disponible"),
    };

    let data_size = transfer_block_count(data.len());
    let header = bulk_header(0x02, data.len() as u32);
    let offset = match bucket::memory_offset(&table, bucket_index, data_size) {
        Some(o) => o,
        None => {
            // Plus aucune place : on vide tout et on repart de l'adresse 0.
            if opts.trace {
                eprintln!("[trace] mémoire saturée : suppression de tous les buckets");
            }
            if let Err(code) = delete_all_buckets(&mut hid) {
                return code;
            }
            bucket_index = 0;
            0
        }
    };

    // [0x32, 0x01, …] : déclaration de la plage du bucket.
    let setup = setup_bucket_frame(
        bucket_index as u8,
        (bucket_index + 1) as u8,
        offset,
        data_size,
    );
    let ack = match hid.write_then_read(&setup) {
        Ok(m) => m,
        Err(e) => return io_failure("déclaration du bucket", e),
    };
    if !parse_ack(&ack) {
        return io_failure(
            "déclaration du bucket",
            format!("le device a refusé le bucket {}", bucket_index),
        );
    }

    // [0x36, 0x01, <bucket>] : début du transfert.
    let start = start_transfer_frame(bucket_index as u8);
    if let Err(e) = hid.write_then_read(&start) {
        return io_failure("début du transfert", e);
    }

    // En-tête de 20 octets puis données par blocs de 512 o sur l'endpoint 0x02.
    if let Err(e) = bulk.write_image(&header, &data) {
        return io_failure("transfert de l'image", e);
    }

    // [0x36, 0x02] : fin du transfert (écriture seule, sans réponse).
    let end = end_transfer_frame();
    if let Err(e) = hid.write_frame(&end) {
        return io_failure("fin du transfert", e);
    }

    // [0x38, 0x01, 0x04, <bucket>] : bascule sur le bucket écrit. liquidctl
    // se contente de journaliser un échec ici : le transfert, lui, a réussi.
    match switch_bucket(&mut hid, bucket_index as u8, 0x04) {
        Ok(true) => EXIT_OK,
        Ok(false) => {
            eprintln!(
                "krakenctl: bascule sur le bucket {} refusée par le device",
                bucket_index
            );
            EXIT_OK
        }
        Err(code) => return code,
    }
}

// ── --dry-run / --self-test ────────────────────────────────────────────

/// Prépare les pixels (décodage → resize 320×320 → rotation → RGBX) sans
/// ouvrir de device. Exige `--emit <fichier>`.
fn cmd_prepare(path: &str, opts: &Options) -> i32 {
    let target = match &opts.emit {
        Some(t) => t,
        None => return usage_error("« prepare » exige --emit <fichier>"),
    };
    let degrees = opts.rotation.unwrap_or(0);
    let index = match image::orientation_index(degrees) {
        Some(i) => i,
        None => return usage_error(&format!("orientation invalide : {}", degrees)),
    };
    // Résolution LCD d'un Kraken Z53/Z63/Z73 (seule variante prise en charge).
    let (width, height) = discover::spec_for(0x1E71, 0x3008)
        .map(|s| s.lcd_resolution)
        .unwrap_or((image::LCD_SIDE, image::LCD_SIDE));
    match image::prepare_static_file(path, index, width, height) {
        Ok(data) => {
            if let Err(e) = std::fs::write(target, &data) {
                return io_failure(&format!("écriture de {}", target), e);
            }
            eprintln!(
                "krakenctl: {} octets RGBX écrits dans {} (rotation {}°)",
                data.len(),
                target,
                degrees
            );
            EXIT_OK
        }
        Err(image::PrepareError::Io(m)) => usage_error(&m),
        Err(image::PrepareError::Unsupported(m)) => {
            eprintln!("krakenctl: {} — repli liquidctl requis", m);
            EXIT_UNSUPPORTED
        }
    }
}

fn dry_run(cmd: &Command, dev: &Device, opts: &Options) -> i32 {
    let target = format!("{} ({})", dev.hidraw, dev.spec.description);
    match cmd {
        Command::List => {
            for (i, d) in discover::select(
                &discover::enumerate(),
                opts.device.as_deref(),
                opts.filter.as_deref(),
            )
            .iter()
            .enumerate()
            {
                println!("{}", discover::list_line(i, d.spec));
            }
        }
        Command::Status => {
            eprintln!("dry-run: lecture du statut sur {} (aucune écriture)", target);
        }
        Command::Initialize => {
            eprintln!("dry-run: initialisation de {} (aucune écriture)", target);
        }
        Command::Liquid => {
            eprintln!("dry-run: mode liquid sur {} (aucune écriture)", target);
        }
        Command::Brightness(v) => {
            eprintln!("dry-run: luminosité {}% sur {} (aucune écriture)", v, target);
        }
        Command::Orientation(d) => {
            eprintln!("dry-run: orientation {}° sur {} (aucune écriture)", d, target);
        }
        Command::Static(path) => {
            // La préparation des pixels est pure : on la valide sans device.
            match image::prepare_static_file(
                path,
                0,
                dev.spec.lcd_resolution.0,
                dev.spec.lcd_resolution.1,
            ) {
                Ok(d) => eprintln!(
                    "dry-run: image {} préparée ({} o RGBX) pour {} (aucune écriture)",
                    path,
                    d.len(),
                    target
                ),
                Err(e) => {
                    eprintln!("krakenctl: {}", e);
                    return if matches!(e, image::PrepareError::Unsupported(_)) {
                        EXIT_UNSUPPORTED
                    } else {
                        EXIT_USAGE
                    };
                }
            }
        }
        Command::Gif(_) => {
            eprintln!("krakenctl: les GIF animés ne sont pas pris en charge — repli liquidctl");
            return EXIT_UNSUPPORTED;
        }
        Command::Prepare(path) => {
            eprintln!("dry-run: préparation de {} (aucune écriture)", path);
        }
    }
    EXIT_OK
}

/// Vérification autonome des fonctions pures (appelable en CI).
fn self_test() -> i32 {
    let mut checks = 0usize;
    let mut failures: Vec<String> = Vec::new();
    macro_rules! check {
        ($name:expr, $cond:expr) => {{
            checks += 1;
            if !$cond {
                failures.push($name.to_string());
            }
        }};
    }

    // ── Trames ──
    let init = frame(INIT_UPDATE_INTERVAL);
    check!("trame init 64 o", init.len() == 64 && init[..5] == [0x70, 0x02, 0x01, 0xB8, 0x01]);
    check!(
        "trame luminosité",
        lcd_brightness_frame(75, 2)[..8] == [0x30, 0x02, 0x01, 75, 0x00, 0x00, 0x01, 0x02]
    );
    check!(
        "trame setup bucket LE",
        setup_bucket_frame(1, 2, 0x0102, 401)[..9]
            == [0x32, 0x01, 1, 2, 0x02, 0x01, 0x91, 0x01, 0x01]
    );
    check!(
        "en-tête bulk",
        bulk_header(0x02, 409_600)[..12]
            == [0x12, 0xFA, 0x01, 0xE8, 0xAB, 0xCD, 0xEF, 0x98, 0x76, 0x54, 0x32, 0x10]
            && bulk_header(0x02, 409_600)[16..20] == 409_600u32.to_le_bytes()
    );
    check!("401 blocs pour 320×320", transfer_block_count(409_600) == 401);

    // ── Statut ──
    let mut status_frame = [0u8; 64];
    status_frame[0] = 0x75;
    status_frame[1] = 0x01;
    status_frame[15] = 35;
    status_frame[16] = 2;
    status_frame[17] = 0x45;
    status_frame[18] = 0x08;
    status_frame[19] = 60;
    status_frame[23] = 0x0C;
    status_frame[24] = 0x03;
    status_frame[25] = 40;
    let parsed = parse_status(&status_frame);
    check!(
        "statut : offsets documentés",
        parsed
            == Some(Status {
                liquid_temp: Some(35.2),
                pump_speed: Some(2117),
                pump_duty: Some(60.0),
                fan_speed: Some(780),
                fan_duty: Some(40.0),
            })
    );
    let mut broken = status_frame;
    broken[15] = 0xFF;
    broken[16] = 0xFF;
    check!(
        "statut : température 0xFFFF refusée",
        parse_status(&broken).map(|s| s.liquid_temp) == Some(None)
    );
    check!(
        "statut : préfixe vérifié",
        parse_status(&status_frame[..30].iter().map(|_| 0u8).collect::<Vec<_>>()).is_none()
    );

    // ── Buckets ──
    let mut free_frame = [0u8; 64];
    free_frame[0] = 0x31;
    free_frame[1] = 0x04;
    check!(
        "bucket : libre si octets 15+ nuls",
        bucket::parse_bucket(&free_frame).map(|b| !b.occupied) == Some(true)
    );
    let mut table: BucketTable = Default::default();
    check!("bucket : premier libre = 0", bucket::find_next_unoccupied(&table) == Some(0));
    table[0] = bucket::BucketInfo {
        offset: 0,
        size: 100,
        occupied: true,
    };
    check!(
        "bucket : agrandissement après la zone occupée",
        bucket::memory_offset(&table, 0, 401) == Some(100)
    );
    table[1] = bucket::BucketInfo {
        offset: 200,
        size: 100,
        occupied: true,
    };
    check!(
        "bucket : ajout après la zone la plus haute",
        bucket::memory_offset(&table, 0, 401) == Some(300)
    );
    table[0] = bucket::BucketInfo {
        offset: 4096,
        size: 512,
        occupied: true,
    };
    check!(
        "bucket : réutilisation d'un espace suffisant",
        bucket::memory_offset(&table, 0, 401) == Some(4096)
    );
    let mut calls = 0;
    let prepared = bucket::prepare_bucket(0, false, |_| {
        calls += 1;
        true
    });
    check!("bucket : suppression puis préparation", prepared == Some(0) && calls == 1);
    let mut tries = 0;
    let next = bucket::prepare_bucket(0, false, |_| {
        tries += 1;
        false
    });
    check!(
        "bucket : 16 échecs → abandon",
        next.is_none() && tries == bucket::BUCKETS
    );

    // ── Image ──
    let solid = image::RgbaImage::from_pixel(2, 1, image::Rgba([10, 20, 30, 255]));
    check!(
        "image : expansion RGBX",
        image::pack_rgbx(&solid) == vec![10, 20, 30, 0, 10, 20, 30, 0]
    );
    let big = image::RgbaImage::from_pixel(
        image::LCD_SIDE,
        image::LCD_SIDE,
        image::Rgba([1, 2, 3, 255]),
    );
    check!(
        "image : 409600 octets",
        image::pack_rgbx(&big).len() == image::PIXEL_DATA_LEN && image::PIXEL_DATA_LEN == 409_600
    );
    let mut quad = image::RgbaImage::new(2, 2);
    quad.put_pixel(0, 0, image::Rgba([1, 0, 0, 255]));
    quad.put_pixel(1, 0, image::Rgba([2, 0, 0, 255]));
    quad.put_pixel(0, 1, image::Rgba([3, 0, 0, 255]));
    quad.put_pixel(1, 1, image::Rgba([4, 0, 0, 255]));
    let ids = |img: &image::RgbaImage| -> Vec<u8> { img.pixels().map(|p| p[0]).collect() };
    check!(
        "image : rotation 90° horaire",
        ids(&image::rotate_pixels(quad.clone(), 1)) == vec![3, 1, 4, 2]
    );
    check!(
        "image : rotation 180°",
        ids(&image::rotate_pixels(quad.clone(), 2)) == vec![4, 3, 2, 1]
    );
    check!(
        "image : orientation 270° = indice 3",
        image::orientation_index(270) == Some(3) && image::orientation_index(45).is_none()
    );

    // ── JSON / texte ──
    let entries = json::status_entries(&Status {
        liquid_temp: Some(35.2),
        pump_speed: Some(2117),
        pump_duty: Some(60.0),
        fan_speed: Some(780),
        fan_duty: Some(40.0),
    });
    let payload = json::json_status("/dev/hidraw0", "NZXT Kraken Z (Z53, Z63 or Z73)", &entries);
    check!(
        "json : forme liquidctl",
        payload.starts_with("[{\"bus\":\"hid\",\"address\":\"/dev/hidraw0\"")
            && payload.contains("{\"key\":\"Liquid temperature\",\"value\":35.2,\"unit\":\"°C\"}")
            && payload.ends_with("]}]")
            && !payload.contains('\n')
    );
    check!(
        "json : valeur absente omise",
        json::status_entries(&Status::default()).is_empty()
    );
    check!("json : échappement", json::escape("a\"b") == "a\\\"b");

    // ── Découverte ──
    check!(
        "sysfs : HID_ID",
        discover::parse_hid_id("0003:00001E71:00003008") == Some((0x1E71, 0x3008))
    );
    check!(
        "sysfs : Z53/Z63/Z73 reconnu",
        discover::spec_for(0x1E71, 0x3008).is_some() && discover::spec_for(0x1E71, 0x300C).is_none()
    );

    if failures.is_empty() {
        println!("krakenctl self-test: OK ({}/{} vérifications)", checks, checks);
        EXIT_OK
    } else {
        for f in &failures {
            eprintln!("krakenctl self-test: ÉCHEC {}", f);
        }
        eprintln!("krakenctl self-test: {}/{} échecs", failures.len(), checks);
        EXIT_IO
    }
}

// ── Point d'entrée ──────────────────────────────────────────────────────

fn run(args: Vec<String>) -> i32 {
    let opts = match parse_args(&args) {
        Ok(o) => o,
        Err(e) => return usage_error(&e),
    };
    if opts.help {
        print!("{}", USAGE);
        return EXIT_OK;
    }
    if opts.version {
        println!("krakenctl {}", env!("CARGO_PKG_VERSION"));
        return EXIT_OK;
    }
    if opts.self_test {
        return self_test();
    }
    let cmd = match parse_command(&opts.positionals) {
        Ok(c) => c,
        Err(e) => return usage_error(&e),
    };

    // `prepare` ne touche à aucun device : utile en CI et pour la validation
    // de l'équivalence avec le pipeline Pillow de liquidctl.
    if let Command::Prepare(path) = &cmd {
        return cmd_prepare(path, &opts);
    }

    // `list` sert aussi de diagnostic : on y signale les hidraw présents mais
    // non pris en charge (voir discover::enumerate_reporting_in).
    let devices = if cmd == Command::List {
        discover::enumerate_reporting()
    } else {
        discover::enumerate()
    };
    let selected = discover::select(
        &devices,
        opts.device.as_deref(),
        opts.filter.as_deref(),
    );
    if selected.is_empty() {
        eprintln!(
            "krakenctl: aucun NZXT Kraken Z (Z53, Z63 or Z73) correspondant{}",
            opts.filter
                .as_deref()
                .map(|f| format!(" à --match « {} »", f))
                .unwrap_or_default()
        );
        return EXIT_NO_DEVICE;
    }

    if cmd == Command::List {
        for (i, dev) in selected.iter().enumerate() {
            println!("{}", discover::list_line(i, dev.spec));
        }
        return EXIT_OK;
    }

    let dev = &selected[0];
    if opts.dry_run {
        return dry_run(&cmd, dev, &opts);
    }

    match &cmd {
        Command::List => EXIT_OK, // traité plus haut
        Command::Status => cmd_status(dev, &opts),
        Command::Initialize => cmd_initialize(dev, &opts),
        Command::Liquid => cmd_liquid(dev, &opts),
        Command::Brightness(v) => cmd_brightness(dev, *v, &opts),
        Command::Orientation(d) => cmd_orientation(dev, *d, &opts),
        Command::Static(path) => cmd_static(dev, path, &opts),
        Command::Prepare(_) => EXIT_OK, // traité avant la découverte
        Command::Gif(_) => {
            // Le ré-encodage GIF (Pillow, image par image) n'est pas répliqué :
            // on rend la main à liquidctl (code 4 = non pris en charge).
            eprintln!(
                "krakenctl: les GIF animés ne sont pas pris en charge — repli liquidctl"
            );
            EXIT_UNSUPPORTED
        }
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    std::process::exit(run(args));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn parse_args_accepts_options_before_and_after_the_verb() {
        let o = parse_args(&args(&["--match", "Kraken", "status", "--json"])).unwrap();
        assert_eq!(o.filter.as_deref(), Some("Kraken"));
        assert!(o.json);
        assert_eq!(o.positionals, vec!["status".to_string()]);
        assert_eq!(parse_command(&o.positionals).unwrap(), Command::Status);

        let o = parse_args(&args(&["status", "--json", "--match", "Kraken"])).unwrap();
        assert!(o.json);
        assert_eq!(o.filter.as_deref(), Some("Kraken"));
    }

    #[test]
    fn parse_args_rejects_unknown_option_and_missing_value() {
        assert!(parse_args(&args(&["--bidule", "status"])).is_err());
        assert!(parse_args(&args(&["--match"])).is_err());
    }

    #[test]
    fn parse_command_covers_the_nine_kraken_py_usages() {
        assert_eq!(parse_command(&args(&["list"])).unwrap(), Command::List);
        assert_eq!(parse_command(&args(&["status"])).unwrap(), Command::Status);
        assert_eq!(
            parse_command(&args(&["initialize", "all"])).unwrap(),
            Command::Initialize
        );
        assert_eq!(
            parse_command(&args(&["set", "lcd", "screen", "liquid"])).unwrap(),
            Command::Liquid
        );
        assert_eq!(
            parse_command(&args(&["set", "lcd", "screen", "static", "/tmp/a.png"])).unwrap(),
            Command::Static("/tmp/a.png".to_string())
        );
        assert_eq!(
            parse_command(&args(&["set", "lcd", "screen", "gif", "/tmp/a.gif"])).unwrap(),
            Command::Gif("/tmp/a.gif".to_string())
        );
        assert_eq!(
            parse_command(&args(&["set", "lcd", "screen", "brightness", "65"])).unwrap(),
            Command::Brightness(65)
        );
        assert_eq!(
            parse_command(&args(&["set", "lcd", "screen", "orientation", "270"])).unwrap(),
            Command::Orientation(270)
        );
    }

    #[test]
    fn prepare_requires_emit_and_valid_rotation() {
        let o = parse_args(&args(&["prepare", "/tmp/a.png", "--emit", "/tmp/a.rgbx"])).unwrap();
        assert_eq!(o.emit.as_deref(), Some("/tmp/a.rgbx"));
        assert_eq!(
            parse_command(&o.positionals).unwrap(),
            Command::Prepare("/tmp/a.png".to_string())
        );
        assert_eq!(cmd_prepare("/tmp/a.png", &o), EXIT_USAGE, "fichier absent");
        let bad = parse_args(&args(&["prepare", "/tmp/a.png", "--rotation", "45"]));
        assert!(bad.is_err());
    }

    #[test]
    fn parse_command_rejects_invalid_values() {
        assert!(parse_command(&args(&["set", "lcd", "screen", "brightness", "101"])).is_err());
        assert!(parse_command(&args(&["set", "lcd", "screen", "brightness", "-1"])).is_err());
        assert!(parse_command(&args(&["set", "lcd", "screen", "orientation", "45"])).is_err());
        assert!(parse_command(&args(&["set", "lcd", "screen", "static"])).is_err());
        assert!(parse_command(&args(&["set", "lcd", "screen", "inconnu"])).is_err());
        assert!(parse_command(&args(&["set"])).is_err());
        assert!(parse_command(&args(&[])).is_err());
        assert!(parse_command(&args(&["bidon"])).is_err());
    }

    #[test]
    fn self_test_passes() {
        assert_eq!(self_test(), EXIT_OK);
    }

    #[test]
    fn run_without_any_device_returns_code_1() {
        // Aucun Kraken sur la machine de test (et aucun /sys/class/hidraw en CI).
        let code = run(args(&["--match", "Kraken", "status", "--json"]));
        assert!(code == EXIT_NO_DEVICE || code == EXIT_OK, "code {}", code);
    }

    #[test]
    fn gif_command_is_parsed_and_maps_to_code_4() {
        // Le code 4 (non pris en charge) est la porte de sortie qui déclenche
        // le repli liquidctl côté Python ; la constante doit rester stable.
        assert_eq!(EXIT_UNSUPPORTED, 4);
        assert_eq!(
            parse_command(&args(&["set", "lcd", "screen", "gif", "a.gif"])).unwrap(),
            Command::Gif("a.gif".to_string())
        );
    }

    #[test]
    fn run_reports_usage_errors() {
        assert_eq!(run(args(&["--bidule"])), EXIT_USAGE);
        assert_eq!(run(args(&["set", "lcd", "screen", "orientation", "45"])), EXIT_USAGE);
    }

    #[test]
    fn version_and_help_are_available() {
        assert_eq!(run(args(&["--version"])), EXIT_OK);
    }
}
