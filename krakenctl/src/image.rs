// krakenctl — préparation des pixels de l'écran LCD (resize 320×320 + rotation)
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/kraken3.py : _prepare_static_file),
// Copyright Tom Frey, Jonas Malaco, Shady Nawara et contributeurs,
// GPL-3.0-or-later. Voir LICENSE.
//
// Pipeline reproduit à l'identique (l'ordre compte) :
//     open(path) → resize(320, 320) → rotate(-90° × rotation) → RGB → RGBX
// soit, en Rust : décodage → resize_exact(CatmullRom) → rotate90/180/270 →
// expansion [R, G, B, 0] (4 octets par pixel, 409 600 octets pour un Z53).
//
// CatmullRom correspond au noyau cubique de Pillow (`Image.BICUBIC`, a = -0,5).
// Les fonctions de ce module sont PURES (hors `prepare_static_file` qui lit le
// fichier) : le test de référence est dans tests/reference.rs.

use ::image::imageops;

// Réexportés pour main.rs / les tests : le module local `image` masque le crate
// homonyme, on repasse donc par des chemins explicites.
pub use ::image::{Rgba, RgbaImage};

/// Côté de l'écran LCD d'un Kraken Z53/Z63/Z73.
pub const LCD_SIDE: u32 = 320;
/// Taille des données de pixels envoyées (320 × 320 × 4).
pub const PIXEL_DATA_LEN: usize = (LCD_SIDE * LCD_SIDE * 4) as usize;

/// Erreurs de préparation de l'image.
#[derive(Debug)]
pub enum PrepareError {
    /// Fichier illisible (absent, permissions).
    Io(String),
    /// Format ou contenu non décodable → repli liquidctl côté Python.
    Unsupported(String),
}

impl std::fmt::Display for PrepareError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PrepareError::Io(m) => write!(f, "image illisible : {}", m),
            PrepareError::Unsupported(m) => write!(f, "image non prise en charge : {}", m),
        }
    }
}

/// Indice d'orientation liquidctl (0/1/2/3 → 0°/90°/180°/270°) à partir de
/// l'angle en degrés (comme `set lcd screen orientation`).
pub fn orientation_index(degrees: u32) -> Option<u8> {
    match degrees {
        0 => Some(0),
        90 => Some(1),
        180 => Some(2),
        270 => Some(3),
        _ => None,
    }
}

/// Applique la rotation liquidctl : `Image.rotate(rotation * -90)` en PIL
/// tourne dans le sens anti-horaire, donc `-90` = 90° horaire.
pub fn rotate_pixels(img: RgbaImage, rotation: u8) -> RgbaImage {
    match rotation & 0x03 {
        1 => imageops::rotate90(&img),
        2 => imageops::rotate180(&img),
        3 => imageops::rotate270(&img),
        _ => img,
    }
}

/// Redimensionne à la résolution LCD puis applique la rotation.
pub fn scale_and_rotate(img: RgbaImage, rotation: u8, width: u32, height: u32) -> RgbaImage {
    let resized = imageops::resize(
        &img,
        width.max(1),
        height.max(1),
        imageops::FilterType::CatmullRom,
    );
    rotate_pixels(resized, rotation)
}

/// Expansion RGBX : [R, G, B, 0] par pixel (l'alpha est ignoré, comme
/// `convert("RGB")` suivi de l'ajout d'un octet nul chez liquidctl).
pub fn pack_rgbx(img: &RgbaImage) -> Vec<u8> {
    let mut out = Vec::with_capacity(img.as_raw().len() / 4 * 4);
    for px in img.pixels() {
        out.extend_from_slice(&[px[0], px[1], px[2], 0]);
    }
    out
}

/// Décodage d'un fichier image, resize LCD, rotation, expansion RGBX.
pub fn prepare_static_file(
    path: &str,
    rotation: u8,
    width: u32,
    height: u32,
) -> Result<Vec<u8>, PrepareError> {
    if !std::path::Path::new(path).is_file() {
        return Err(PrepareError::Io(format!("fichier introuvable : {}", path)));
    }
    let decoded = image::open(path)
        .map_err(|e| PrepareError::Unsupported(format!("{} ({})", e, path)))?;
    let rgba = decoded.to_rgba8();
    let out = pack_rgbx(&scale_and_rotate(rgba, rotation, width, height));
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid(w: u32, h: u32, c: [u8; 4]) -> RgbaImage {
        RgbaImage::from_pixel(w, h, Rgba(c))
    }

    /// Image 2×2 à quatre couleurs distinctes, dans l'ordre de lecture.
    fn quad() -> RgbaImage {
        let mut img = RgbaImage::new(2, 2);
        img.put_pixel(0, 0, Rgba([1, 0, 0, 255])); // haut-gauche
        img.put_pixel(1, 0, Rgba([2, 0, 0, 255])); // haut-droite
        img.put_pixel(0, 1, Rgba([3, 0, 0, 255])); // bas-gauche
        img.put_pixel(1, 1, Rgba([4, 0, 0, 255])); // bas-droite
        img
    }

    fn ids(img: &RgbaImage) -> Vec<u8> {
        img.pixels().map(|p| p[0]).collect()
    }

    #[test]
    fn pack_rgbx_is_rgba_with_zero_alpha() {
        let img = solid(2, 1, [10, 20, 30, 255]);
        assert_eq!(pack_rgbx(&img), vec![10, 20, 30, 0, 10, 20, 30, 0]);
    }

    #[test]
    fn pack_rgbx_length_is_409600_for_z53() {
        let img = solid(LCD_SIDE, LCD_SIDE, [0x11, 0x22, 0x33, 0xFF]);
        let data = pack_rgbx(&img);
        assert_eq!(data.len(), PIXEL_DATA_LEN);
        assert_eq!(data.len(), 409_600);
        assert!(data.chunks(4).all(|p| p[3] == 0));
        assert_eq!(&data[..4], &[0x11, 0x22, 0x33, 0]);
    }

    #[test]
    fn rotation_zero_is_identity() {
        assert_eq!(ids(&rotate_pixels(quad(), 0)), vec![1, 2, 3, 4]);
    }

    #[test]
    fn rotation_one_is_clockwise_90() {
        // 90° horaire : la colonne de gauche (1,3) devient la ligne du haut.
        assert_eq!(ids(&rotate_pixels(quad(), 1)), vec![3, 1, 4, 2]);
    }

    #[test]
    fn rotation_two_and_three() {
        assert_eq!(ids(&rotate_pixels(quad(), 2)), vec![4, 3, 2, 1]);
        assert_eq!(ids(&rotate_pixels(quad(), 3)), vec![2, 4, 1, 3]);
    }

    #[test]
    fn orientation_index_matches_liquidctl_degrees() {
        assert_eq!(orientation_index(0), Some(0));
        assert_eq!(orientation_index(90), Some(1));
        assert_eq!(orientation_index(180), Some(2));
        assert_eq!(orientation_index(270), Some(3));
        assert_eq!(orientation_index(45), None);
        assert_eq!(orientation_index(360), None);
    }

    #[test]
    fn scale_divides_dimensions_and_keeps_color() {
        let img = solid(640, 640, [200, 100, 50, 255]);
        let out = scale_and_rotate(img, 0, 320, 320);
        assert_eq!(out.dimensions(), (320, 320));
        assert!(out.pixels().all(|p| p.0 == [200, 100, 50, 255]));
    }

    #[test]
    fn scale_of_two_horizontal_halves_keeps_both_halves() {
        // 640×640 : moitié gauche rouge, moitié droite bleue → la colonne 160
        // (centre de la sortie 320×320) bascule d'un côté à l'autre.
        let mut img = solid(640, 640, [255, 0, 0, 255]);
        for y in 0..640 {
            for x in 320..640 {
                img.put_pixel(x, y, Rgba([0, 0, 255, 255]));
            }
        }
        let out = scale_and_rotate(img, 0, 320, 320);
        assert_eq!(out.get_pixel(10, 10).0[..3], [255, 0, 0]);
        assert_eq!(out.get_pixel(300, 300).0[..3], [0, 0, 255]);
    }

    #[test]
    fn rotation_after_scale_turns_halves_90_degrees() {
        let mut img = solid(640, 640, [255, 0, 0, 255]);
        for y in 0..640 {
            for x in 320..640 {
                img.put_pixel(x, y, Rgba([0, 0, 255, 255]));
            }
        }
        let out = scale_and_rotate(img, 1, 320, 320);
        // 90° horaire : la moitié droite (bleue) passe en bas.
        assert_eq!(out.get_pixel(160, 20).0[..3], [255, 0, 0]);
        assert_eq!(out.get_pixel(160, 300).0[..3], [0, 0, 255]);
    }

    #[test]
    fn missing_file_is_an_io_error() {
        let err = prepare_static_file("/tmp/krakenctl-inexistant-xyz.png", 0, 320, 320)
            .expect_err("fichier absent");
        assert!(matches!(err, PrepareError::Io(_)));
    }

    /// FNV-1a 64 bits (pas de dépendance de hachage dans le binaire).
    fn fnv1a64(data: &[u8]) -> u64 {
        let mut hash: u64 = 0xcbf29ce484222325;
        for b in data {
            hash ^= *b as u64;
            hash = hash.wrapping_mul(0x100000001b3);
        }
        hash
    }

    /// Référence EXACTE produite par Pillow (pipeline de liquidctl) :
    ///     Image.open(ref320.png).resize((320,320)).rotate(rot*-90)
    ///         .convert("RGB") → expansion [R,G,B,0]
    /// Le fixture fait 320×320, taille pour laquelle le resize de Pillow est
    /// l'identité (vérifié) : la référence est donc reproductible à l'octet
    /// près, sans stocker 409 600 octets dans le dépôt.
    #[test]
    fn matches_pillow_reference_byte_for_byte() {
        let path = format!(
            "{}/tests/fixtures/ref320.png",
            env!("CARGO_MANIFEST_DIR")
        );
        let expected: [u64; 4] = [
            0x42f84fa2bf987dbb,
            0x7f352fb352b404eb,
            0x4a87938abcf480bf,
            0xf613dac4cba93c6f,
        ];
        for (rotation, want) in expected.iter().enumerate() {
            let data = prepare_static_file(&path, rotation as u8, 320, 320)
                .expect("fixture décodable");
            assert_eq!(data.len(), 409_600, "rotation {}", rotation);
            assert_eq!(fnv1a64(&data), *want, "rotation {}", rotation);
        }
    }

    #[test]
    fn fixture_is_decoded_with_the_expected_quadrants() {
        let path = format!(
            "{}/tests/fixtures/ref320.png",
            env!("CARGO_MANIFEST_DIR")
        );
        let data = prepare_static_file(&path, 0, 320, 320).unwrap();
        let pixel = |x: usize, y: usize| -> [u8; 4] {
            let i = (y * 320 + x) * 4;
            [data[i], data[i + 1], data[i + 2], data[i + 3]]
        };
        assert_eq!(pixel(10, 40), [255, 0, 0, 0], "haut-gauche rouge");
        assert_eq!(pixel(300, 40), [0, 255, 0, 0], "haut-droite vert");
        assert_eq!(pixel(10, 300), [0, 0, 255, 0], "bas-gauche bleu");
        assert_eq!(pixel(250, 300), [255, 255, 0, 0], "bas-droite jaune");
        // Rotation 90° horaire : (x, y) → (319 - y, x), donc le quadrant rouge
        // (x < 160, y < 160) se retrouve en haut à droite.
        let rot = prepare_static_file(&path, 1, 320, 320).unwrap();
        let i = (40 * 320 + 300) * 4;
        assert_eq!(&rot[i..i + 4], &[255, 0, 0, 0]);
    }
}
