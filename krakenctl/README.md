# krakenctl

Binaire natif de contrôle de l'écran LCD des refroidissements **NZXT Kraken Z**
(Z53, Z63, Z73) — remplacement du sous-processus `liquidctl` utilisé par BxRGB
(`ballistix/kraken.py`), qui représentait le principal poste de CPU du daemon
(~0,25-0,6 s de CPU par appel, 2 appels par cycle de monitoring).

## Licence

**GPL-3.0-or-later**, comme `liquidctl` dont ce binaire est une œuvre dérivée :
le protocole HID, l'allocation des buckets et le format de sortie sont
transcrits de `liquidctl/driver/kraken3.py`, `driver/usb.py` et `driver/hwmon.py`
(liquidctl 1.16.0, Copyright Tom Frey, Jonas Malaco, Shady Nawara et
contributeurs). Voir `LICENSE` (texte intégral) et l'en-tête SPDX de chaque
fichier source.

## Ce qui est répliqué

| Élément | Source liquidctl | Implémentation |
| --- | --- | --- |
| Trames HID 64 o complétées par des zéros | `KrakenX3._write` | `proto.rs` |
| Initialisation (`70 02…`, `70 01`, `10 01`, `30 01`, `20 03`) | `KrakenZ3.initialize` | `main.rs:cmd_initialize` |
| Statut (`74 01` → `75 01`, offsets 15/16/17/18/19/23/24/25) | `_get_status_directly` | `proto.rs:parse_status` |
| Statut via hwmon (sans ouvrir le device) | `HwmonDevice` | `hwmon.rs` |
| Luminosité / orientation (lecture préalable de `30 01`) | `KrakenZ3.set_screen` | `main.rs:cmd_brightness/orientation` |
| Mode liquid (`38 01 02 00`) | `_switch_bucket(0, 2)` | `main.rs:cmd_liquid` |
| Interrogation des 16 buckets (`30 04 <i`) | `_query_buckets` | `main.rs:cmd_static` + `bucket.rs` |
| Allocation mémoire des buckets | `_get_bucket_memory_offset` | `bucket.rs:memory_offset` |
| Suppression / préparation (`32 02`, `32 01`) | `_prepare_bucket`, `_setup_bucket` | `bucket.rs:prepare_bucket` |
| Transfert bulk (en-tête 20 o + blocs de 512 o sur l'EP 0x02) | `_send_data` | `bulk.rs` |
| Pixels : `resize(320×320)` → `rotate(-90°×n)` → RGB → RGBX | `_prepare_static_file` | `image.rs` |
| Sortie `status` (JSON et arbre texte) | `cli.py` | `json.rs` |

**Refus explicite** : si la température renvoyée par le firmware vaut
`[0xFF, 0xFF]` (défaut firmware = 6553,5 °C), la valeur est **omise** (jamais
remplacée par 0 ni écrite dans le JSON) — `proto.rs:parse_status`.

## Différences assumées avec liquidctl

- **GIF animé** : non pris en charge (le ré-encodage image par image de Pillow
  n'est pas répliqué). `krakenctl` sort avec le **code 4**, ce qui déclenche le
  repli `liquidctl` côté Python (`ballistix/kraken.py:kraken_set_lcd_image`).
  Tout format d'image non décodable (PNG/JPEG seuls sont embarqués) suit le
  même chemin.
- **Famille Z 2023/2024** (0x300C, 0x300E, 0x3012, 0x3014 : résolutions 640/240,
  packing rgb16, endpoint bulk 2 Mo) : non prises en charge, seules
  `1e71:3008` (Z53/Z63/Z73) sont reconnues. `krakenctl list` ne les voit donc
  pas : si le binaire est présent et que le device n'est pas un 3008, BxRGB
  doit retomber sur `liquidctl` (non fait ici : le Z53 est le seul device
  cible).
- **Budget de temps** : 10 s au total (chaque attente est tronquée au temps
  restant) au lieu de `12 × 5 s` en cas de device muet, pour rester sous le
  timeout de 15 s de `_run_cmd`.
- **Échec de `_setup_bucket`** : liquidctl journalise et poursuit ; ici la
  commande échoue (code 3) car le transfert n'a alors aucune chance d'aboutir.
  L'échec de la bascule finale (`38 01 04 <bucket>`) reste, comme chez
  liquidctl, un simple avertissement (le transfert, lui, a réussi).

## Architecture

| Module | Rôle | I/O |
| --- | --- | --- |
| `main.rs` | parsing CLI, dispatch, orchestration, `--dry-run`, `--self-test` | oui |
| `discover.rs` | énumération sysfs (`/sys/class/hidraw/hidraw*/device/uevent`), table VID:PID | lecture sysfs |
| `hid.rs` | `/dev/hidrawN` non bloquant + `poll()` (timeout 5 s), `drain`, `read_until` | HID |
| `bulk.rs` | `rusb` (libusb-1.0) : claim de l'interface, bulk OUT 0x02 par blocs de 512 o | USB |
| `proto.rs` | constructeurs de trames et parseurs de réponses — **pur** | non |
| `bucket.rs` | allocation mémoire des 16 buckets — **pur** (suppression injectée) | non |
| `image.rs` | décodage PNG/JPEG, resize 320×320, rotation, expansion RGBX — **pur** hors lecture de fichier | fichier |
| `hwmon.rs` | lecture `/sys/class/hidraw/hidrawN/device/hwmon/hwmonM/*` | sysfs |
| `json.rs` | sortie JSON à forme fixe (pas de serde) et arbre texte — **pur** | non |

Dépendances : `rustix` (poll), `rusb` avec libusb **compilé depuis les sources
embarquées** (`vendored` : aucun en-tête ni `libusb-1.0-0-dev` requis au build),
`image` (features `png`, `jpeg` seulement). Pas de `clap`, pas de `serde`.
Profil release : `lto = "thin"`, `strip`, `panic = "abort"` → binaire ~1,3 Mo.

## Contrat CLI

Les 9 usages de `ballistix/kraken.py` sont acceptés tels quels :

```
krakenctl [--match <substr>] list
krakenctl [--match <substr>] status [--json]
krakenctl [--match <substr>] initialize [all]
krakenctl [--match <substr>] set lcd screen liquid
krakenctl [--match <substr>] set lcd screen static <image>
krakenctl [--match <substr>] set lcd screen gif <gif>          # code 4
krakenctl [--match <substr>] set lcd screen brightness <0-100>
krakenctl [--match <substr>] set lcd screen orientation <0|90|180|270>
```

Options reconnues avant ou après le verbe : `--match`, `--json`, `--device
<hidrawN>`, `--dry-run`, `--trace`, `--emit <fichier>`, `--rotation <deg>`,
`--self-test`, `-h/--help`, `-V/--version`.
Aide dev/CI : `krakenctl prepare <image> --emit <out> [--rotation 90]` prépare
les pixels sans aucun device.

Codes de sortie : `0` succès · `1` device absent / pas de correspondance
`--match` · `2` arguments invalides · `3` erreur USB/HID · `4` opération non
prise en charge (repli `liquidctl`).

Stdout ne porte que des données exploitables (ligne(s) `Device #N: …, JSON,
arbre, ou rien) ; stderr porte un message court par ligne, sans couleur.

`list` est la commande de diagnostic : les nœuds hidraw présents mais non
pris en charge y sont nommés sur stderr (ex. `krakenctl: hidraw0: 1e71:300c
non pris en charge`), de sorte qu'« aucun Kraken détecté » ne soit plus
confondu avec « pas de support du tout ». Les autres verbes restent muets
sur ces nœuds.

Exemple de sortie `status --json` (forme réelle de `liquidctl status --json`) :

```json
[{"bus":"hid","address":"/dev/hidraw0","description":"NZXT Kraken Z (Z53, Z63 or Z73)","status":[{"key":"Liquid temperature","value":35.2,"unit":"°C"},{"key":"Pump speed","value":2117,"unit":"rpm"},{"key":"Pump duty","value":60,"unit":"%"},{"key":"Fan speed","value":780,"unit":"rpm"},{"key":"Fan duty","value":40,"unit":"%"}]}]
```

## Tests

```
cargo test --release --locked     # 84 tests (fonctions pures + fixtures)
cargo build --release --locked    # ~1,3 Mo
./target/release/krakenctl --self-test   # 25 vérifications, code 0/3
```

⚠ **Build Docker** : l'étage `rust` du `Dockerfile` compile d'abord un
`fn main() {}` factice (cache des dépendances) puis les vraies sources. Comme
`COPY` préserve les mtimes du contexte (plus anciens que l'artefact factice),
cargo jugeait la 2ᵉ compilation « fraîche » et l'image embarquait un binaire
muet (code 0, aucune sortie). Le `Dockerfile` fait donc un `touch` des sources
avant le second build et **vérifie la sortie** de `--self-test` par un `grep`
(le code de retour seul ne prouve rien : un binaire factice sort en 0).

`tests/fixtures/ref320.png` est un fixture 320×320 ; à cette taille le
`resize` de Pillow est l'identité (vérifié), donc les empreintes FNV-1a du test
`matches_pillow_reference_byte_for_byte` sont une référence **exacte** du
pipeline de liquidctl pour les 4 orientations (rotation + expansion RGBX).

## Limites connues

- **Aucun test sur matériel** : le protocole (trames HID, buckets, bulk) est
  vérifié contre la source de liquidctl 1.16.0 et les fixtures, mais jamais
  contre un Kraken Z53 réel dans cet environnement (aucun `/dev/hidraw*`, aucun
  `/dev/bus/usb`).
- Écriture directe sur `/dev/hidrawN` : même chemin syscall que le backend
  hidraw de hidapi (utilisé par liquidctl quand il est compilé ainsi), mais si
  le firmware exige une requête `SET_REPORT` par identifiant de rapport non
  déclaré dans le descripteur, le noyau renverrait `EINVAL`. À valider sur la
  machine réelle (un `--trace` montre immédiatement l'erreur).
- Le resize Rust (`image` + `FilterType::CatmullRom`) diffère de Pillow
  (`BICUBIC`, même noyau) de ±1-2 niveaux sur 0,7 à 5 % des octets (mesuré sur
  un rendu BxRGB 640×640 et sur un dégradé) : invisible à l'œil, mais pas
  bit-identique.
- Le port série de l'interface bulk (endpoint 0x02) est cherché dans les
  descripteurs de configuration : si libusb n'expose pas la configuration
  active sans `set_configuration`, l'ouverture échoue avec un message explicite
  (code 3).

## À valider sur la machine réelle

```bash
krakenctl --match Kraken list                 # doit lister le Z53
krakenctl --match Kraken status --json        # valeurs + unités
krakenctl --match Kraken initialize all
krakenctl --match Kraken status --json        # relecture après init
krakenctl --match Kraken set lcd screen liquid
krakenctl --match Kraken set lcd screen static ~/.config/ballistix/kraken/screen.png --trace
python - <<'PY'                             # comparaison avec liquidctl
...
PY
```

Points d'attention, dans cet ordre :

1. `list` voit-il le device (sysfs `HID_ID=0003:00001E71:00003008`) ?
2. `initialize all` (drain + 5 commandes + réponses) sans `EINVAL`/timeout ?
3. `status --json` : le JSON est-il accepté par `_parse_status_json` de
   `ballistix/kraken.py` (clés, unités, valeurs) ? Comparer à
   `liquidctl --match Kraken status --json`.
4. `set lcd screen static` : l'image s'affiche-t-elle, et est-elle orientée
   comme avec liquidctl (rotation selon l'orientation courante) ?
5. `set lcd screen brightness/orientation` puis relire `30 01` (`--trace`).
6. Repli : renommer `krakenctl` et vérifier que `kraken_available()` bascule sur
   liquidctl (et que le GIF animé passe toujours).

