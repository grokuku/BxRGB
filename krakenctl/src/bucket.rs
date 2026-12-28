// krakenctl — allocation des « buckets » d'image du Kraken Z
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Œuvre dérivée de liquidctl 1.16.0 (driver/kraken3.py : _query_buckets,
// _find_next_unoccupied_bucket, _get_bucket_memory_offset, _prepare_bucket,
// _delete_all_buckets), Copyright Tom Frey, Jonas Malaco, Shady Nawara et
// contributeurs, GPL-3.0-or-later. Voir LICENSE.
//
// Module PUR : la seule I/O (suppression d'un bucket) est injectée sous forme
// de closure, ce qui rend l'allocation entièrement testable sans device.

/// Nombre de buckets exposés par le firmware.
pub const BUCKETS: usize = 16;
/// Mémoire LCD totale (Kio dans les calculs de liquidctl : `_LCD_TOTAL_MEMORY`).
pub const LCD_TOTAL_MEMORY: u32 = 24320;

/// État d'un bucket tel que renvoyé par `[0x30, 0x04, <index>]`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct BucketInfo {
    /// Adresse de départ en mémoire (msg[17] | msg[18]<<8).
    pub offset: u16,
    /// Taille allouée (msg[19] | msg[20]<<8).
    pub size: u16,
    /// Vrai si la trame réponse n'est pas entièrement nulle à partir de
    /// l'octet 15 (`any(bucketInfo[15:])`).
    pub occupied: bool,
}

pub type BucketTable = [BucketInfo; BUCKETS];

/// Décode la réponse d'interrogation d'un bucket.
/// Un bucket est libre quand les octets 15 et suivants sont tous à zéro.
pub fn parse_bucket(msg: &[u8]) -> Option<BucketInfo> {
    if msg.len() <= 20 {
        return None;
    }
    let offset = u16::from_le_bytes([msg[17], msg[18]]);
    let size = u16::from_le_bytes([msg[19], msg[20]]);
    let occupied = msg[15..].iter().any(|&b| b != 0);
    Some(BucketInfo {
        offset,
        size,
        occupied,
    })
}

/// Premier bucket libre, `None` si les 16 sont occupés.
pub fn find_next_unoccupied(table: &BucketTable) -> Option<usize> {
    table.iter().position(|b| !b.occupied)
}

/// Adresse mémoire à utiliser pour écrire `data_size` blocs dans `index`.
///
/// Transcription exacte de `KrakenZ3._get_bucket_memory_offset` (kraken3.py),
/// y compris ses unités : `data_size` est en blocs de 1024 o alors que
/// `BucketInfo::size` est la valeur brute annoncée par le firmware.
/// `None` correspond au `-1` de liquidctl : plus aucune place → il faut vider
/// tous les buckets et repartir de zéro.
pub fn memory_offset(table: &BucketTable, index: usize, data_size: u16) -> Option<u16> {
    let current = *table.get(index)?;
    if data_size <= current.size {
        return Some(current.offset);
    }

    let cur_off = current.offset as u32;
    let mut min_occupied = cur_off;
    let mut max_occupied = 0u32;
    let mut existing_within_range = false;

    for (i, bucket) in table.iter().enumerate() {
        let start = bucket.offset as u32;
        let end = start + bucket.size as u32;
        if end > max_occupied {
            max_occupied = end;
        }
        if start < min_occupied {
            min_occupied = start;
        }
        if (start > cur_off && start < cur_off + data_size as u32)
            || (start < cur_off && end > start)
            || (start == cur_off && i != index)
        {
            existing_within_range = true;
        }
    }

    if !existing_within_range {
        return Some(current.offset);
    }
    if max_occupied + (data_size as u32) < LCD_TOTAL_MEMORY {
        return Some(max_occupied as u16);
    }
    if (data_size as u32) < min_occupied {
        return Some(0);
    }
    None
}

/// Déroulé de `_prepare_bucket(bucketIndex, bucketFilled)` : supprime le
/// bucket courant ; si la suppression échoue, essaie le suivant ; si le
/// bucket contenait des données, le supprime une seconde fois.
///
/// `delete` est l'action de suppression (renvoie vrai en cas de succès).
/// Retourne l'index du bucket prêt, ou `None` si les 16 buckets ont échoué
/// (liquidctl lèverait `AssertionError: reached max bucket`).
pub fn prepare_bucket<F>(start_index: usize, filled: bool, mut delete: F) -> Option<usize>
where
    F: FnMut(usize) -> bool,
{
    let mut index = start_index;
    let mut filled = filled;
    loop {
        if index >= BUCKETS {
            return None;
        }
        if !delete(index) {
            index += 1;
            filled = true; // un bucket suivant est supposé déjà rempli
            continue;
        }
        if filled {
            filled = false; // second passage, sans re-suppression
            continue;
        }
        return Some(index);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn free_table() -> BucketTable {
        [BucketInfo::default(); BUCKETS]
    }

    fn bucket_of(offset: u16, size: u16) -> BucketInfo {
        BucketInfo {
            offset,
            size,
            occupied: true,
        }
    }

    #[test]
    fn parse_bucket_free_when_bytes_from_15_are_zero() {
        let mut m = [0u8; 64];
        m[0] = 0x31;
        m[1] = 0x04;
        let b = parse_bucket(&m).unwrap();
        assert_eq!(b, BucketInfo::default());
        assert!(!b.occupied);
    }

    #[test]
    fn parse_bucket_reads_little_endian_offset_and_size() {
        let mut m = [0u8; 64];
        m[0] = 0x31;
        m[1] = 0x04;
        m[14] = 0x01;
        m[15] = 0x02; // octet d'occupation (index de bucket)
        m[17] = 0x00;
        m[18] = 0x04; // offset = 1024
        m[19] = 0x91;
        m[20] = 0x01; // size = 401
        let b = parse_bucket(&m).unwrap();
        assert!(b.occupied);
        assert_eq!(b.offset, 1024);
        assert_eq!(b.size, 401);
    }

    #[test]
    fn parse_bucket_needs_21_bytes() {
        assert!(parse_bucket(&[0u8; 20]).is_none());
        assert!(parse_bucket(&[0u8; 21]).is_some());
    }

    #[test]
    fn find_next_unoccupied_picks_first_free_slot() {
        let mut t = free_table();
        assert_eq!(find_next_unoccupied(&t), Some(0));
        t[0] = bucket_of(0, 401);
        t[1] = bucket_of(1024, 401);
        assert_eq!(find_next_unoccupied(&t), Some(2));
        for slot in t.iter_mut() {
            *slot = bucket_of(1024, 401);
        }
        assert_eq!(find_next_unoccupied(&t), None);
    }

    #[test]
    fn memory_offset_reuses_bucket_when_big_enough() {
        // Le bucket 0 couvre déjà 512 blocs : rien à déplacer.
        let mut t = free_table();
        t[0] = bucket_of(2048, 512);
        assert_eq!(memory_offset(&t, 0, 401), Some(2048));
    }

    #[test]
    fn memory_offset_grows_bucket_when_no_overlap() {
        // Bucket 0 : offset 0, taille 100. Aucun autre bucket → agrandissement
        // à la fin de la zone occupée (0 + 100 = 100).
        let mut t = free_table();
        t[0] = bucket_of(0, 100);
        assert_eq!(memory_offset(&t, 0, 401), Some(100));
    }

    /// Table réaliste : les 16 buckets sont TOUJOURS présents (les buckets
    /// libres ont une trame nulle, donc offset 0 / taille 0) — c'est ce que
    /// voit `_get_bucket_memory_offset` chez liquidctl.
    #[test]
    fn memory_offset_grows_bucket_when_all_slots_are_zeroed() {
        let mut t = free_table();
        t[0] = bucket_of(0, 100);
        // Les 15 autres buckets sont à (0, 0) : même offset que le bucket
        // courant → conflit → agrandissement après la zone occupée (100).
        assert_eq!(memory_offset(&t, 0, 401), Some(100));
    }

    #[test]
    fn memory_offset_keeps_offset_when_it_is_the_only_used_zone() {
        // Bucket 0 à 4096 : aucun autre bucket ne démarre à 4096 et aucun
        // chevauchement → adresse conservée.
        let mut t = free_table();
        t[0] = bucket_of(4096, 100);
        assert_eq!(memory_offset(&t, 0, 401), Some(4096));
    }

    #[test]
    fn memory_offset_appends_after_highest_used_byte() {
        // Bucket 0 : 0..100. Bucket 1 : 200..300 → chevauchement (200 ∈ ]0,401[)
        // → ajout après la zone occupée : maxOccupied = 300.
        let mut t = free_table();
        t[0] = bucket_of(0, 100);
        t[1] = bucket_of(200, 100);
        assert_eq!(memory_offset(&t, 0, 401), Some(300));
    }

    #[test]
    fn memory_offset_starts_at_zero_when_low_memory_is_free() {
        // Tous les buckets occupés, chevauchement (2100 ∈ ]2000,2401[) et plus
        // de place à la fin (maxOccupied ≈ 25100) : dataSize (401) < minOccupied
        // (2000) → on repart de zéro.
        let mut t = [bucket_of(9000, 100); BUCKETS];
        t[0] = bucket_of(2000, 100);
        t[1] = bucket_of(2100, 23000);
        assert_eq!(memory_offset(&t, 0, 401), Some(0));
    }

    #[test]
    fn memory_offset_gives_up_when_device_is_full() {
        // Chevauchement, plus de place à la fin, et minOccupied = 0 (des buckets
        // libres à l'adresse 0) → aucune solution : None (= -1 chez liquidctl
        // → suppression générale de tous les buckets).
        let mut t = free_table();
        t[0] = bucket_of(0, 100);
        t[1] = bucket_of(50, 24300);
        assert_eq!(memory_offset(&t, 0, 401), None);
    }

    #[test]
    fn prepare_bucket_deletes_twice_a_filled_bucket() {
        let mut calls = Vec::new();
        let idx = prepare_bucket(2, true, |i| {
            calls.push(i);
            true
        });
        assert_eq!(idx, Some(2));
        assert_eq!(calls, vec![2, 2], "un bucket rempli est supprimé deux fois");
    }

    #[test]
    fn prepare_bucket_deletes_once_an_unoccupied_bucket() {
        let mut calls = Vec::new();
        let idx = prepare_bucket(2, false, |i| {
            calls.push(i);
            true
        });
        assert_eq!(idx, Some(2));
        assert_eq!(calls, vec![2]);
    }

    #[test]
    fn prepare_bucket_tries_next_bucket_on_failure() {
        // Le bucket 0 refuse la suppression (code 0x9) → on passe au 1, qui
        // est alors considéré comme rempli (double suppression).
        let mut calls = Vec::new();
        let idx = prepare_bucket(0, false, |i| {
            calls.push(i);
            i != 0
        });
        assert_eq!(idx, Some(1));
        assert_eq!(calls, vec![0, 1, 1]);
    }

    #[test]
    fn prepare_bucket_fails_after_sixteen_failures() {
        let idx = prepare_bucket(0, false, |_| false);
        assert_eq!(idx, None);
    }

    #[test]
    fn prepare_bucket_from_zero_when_no_free_slot() {
        // liquidctl : _prepare_bucket(0, True) quand aucun bucket libre.
        let mut calls = Vec::new();
        let idx = prepare_bucket(0, true, |i| {
            calls.push(i);
            true
        });
        assert_eq!(idx, Some(0));
        assert_eq!(calls, vec![0, 0]);
    }
}
