# Carte mère (ASUS Aura) — sonde et validation terrain

> But : **découvrir** le contrôleur Aura de la carte mère
> (ASUS TUF Gaming X570-PLUS, HID `0b05:18f3`) puis **valider sur le matériel**
> l'onglet « 🖥 Carte mère » de BxRGB.
>
> Le container de développement (sans `/dev/hidraw` Aura) ne permet AUCUNE de
> ces vérifications : tout ce document s'exécute **dans le container BxRGB,
> sur le PC qui porte la carte mère**.

## 0. Lancer la sonde (LECTURE SEULE)

Le contrôleur expose **deux interfaces HID** et une seule accepte les
écritures : la sonde les sonde toutes les deux et dit laquelle répond
`EC 30`.

```bash
# Dans le container (le nœud /dev/hidraw* de l'hôte y est monté)
docker exec bxrgb python3 /app/tools/aura_probe.py

# Variante JSON (archivage) ou depuis la racine du dépôt :
docker exec bxrgb python3 /app/tools/aura_probe.py --json
python3 tools/aura_probe.py
```

Ce que la sonde émet : **uniquement** les deux requêtes d'identification
(`EC 82` firmware, `EC B0` table de configuration). Aucun opcode d'état
(mode, couleur, commit NVRAM, mode direct) n'est présent dans le script : la
carte mère n'est pas modifiée.

Ce qu'elle doit afficher (exemple avec un X570-PLUS) :

```
1) Nœuds hidraw vus (2)
   • hidraw3  0003:00000B05:000018F3  ASUS AURA LED Controller  [input2]  ← CANDIDAT 0b05:18f3
   • hidraw4  0003:00000B05:000018F3  ASUS AURA LED Controller  [input3]  ← CANDIDAT 0b05:18f3
2) Sonde des candidats (2)
   • /dev/hidraw3 : ✗ écriture refusée : [Errno 5] Input/output error
   • /dev/hidraw4 : EC B0 → EC 30 ✓
       firmware (EC 82) : AULA3-6K75-0109
       table brute (reply[4..63]) : 1e9f03010000783c...
3) Nœud ÉLU (celui qui accepte les écritures)
   /dev/hidraw4 — seul nœud à répondre EC 30
4) Topologie décodée
   1 canal(aux) ARGB · 8 LED soudées · 2 header(s) RGB 12V   (total canal carte : 10)
   offsets : reply[6]=1  reply[31]=10  reply[33]=2
   numérotation d'effet : carte = canal 0, ARGB i = canal i+1
5) Table brute (reply offsets 4..63) pour vérification
    0000  1e 9f 03 01 00 00 78 3c ...
```

Codes de sortie : `0` = un contrôleur a répondu, `1` = échec (la dernière
ligne du rapport donne la cause : aucun nœud hidraw, aucun `0b05:18f3`,
droits, timeout).

## 1. Ce que la sonde apprend (et ce qu'on en fait)

| Réponse | Offsets | Utilisé pour |
| --- | --- | --- |
| `EC 82` → `EC 02` | 2..17 ASCII | firmware (affiché, et préfixe `AULA3-AR32` ⇒ numérotation des canaux) |
| `EC B0` → `EC 30` | 6 | nombre de canaux ARGB |
| `EC B0` → `EC 30` | 31 | LED du canal « carte » (soudées **+** headers 12 V) |
| `EC B0` → `EC 30` | 33 | nombre de headers RGB 12 V (chacun = 1 « LED » du total ci-dessus) |

Garde-fous (règles OpenRGB) : `headers > total` ⇒ headers ignorés ;
`> 8` canaux ARGB ⇒ réponse jugée malformée (aucune topologie retenue).
Rien n'est codé en dur : la configuration garde `topology: null` tant que la
carte ne l'a pas dit, et un « Enregistrer » la fige.

## 2. Limites du protocole (affichées dans l'UI, pas cachées)

1. **Canal 0 = LED soudées + headers RGB 12 V.** En mode « effet », les deux
   sont le même canal : impossible d'éteindre les headers séparément. Seul un
   header ARGB Gen2 est un canal distinct.
2. **Un mode dynamique est global.** Respiration / cycle / arc-en-ciel
   s'appliquent à TOUS les canaux ; seul « Statique » permet une couleur par
   zone, et « Éteint » éteint tout.
3. **Aucun readback.** Le contrôleur ne renvoie ni son mode ni ses couleurs
   courantes : la référence est `config.json` (section `aura`). `ok` dans la
   réponse de `/api/aura/apply` veut dire « trames écrites sans erreur » —
   le contrôleur n'acquitte rien.
4. **Ni vitesse ni luminosité sur le fil.** Le protocole d'effet documenté
   n'expose pas ces champs : les deux curseurs sont mémorisés dans la
   référence mais n'émettent aucune trame (TODO : à confirmer sur matériel,
   cf. §4).

## 3. Recette manuelle (après la sonde)

1. Ouvrir l'UI → onglet **🖥 Carte mère**.
   - Colonne 1 : « Détecté », le `/dev/hidrawN` **élu** (celui de la sonde),
     le firmware, et la topologie lue (« 1 canal ARGB · 8 LED carte ·
     2 headers 12V »).
   - Colonne 3 : une carte par canal, avec son adresse
     `Aura 0b05:18f3 · canal N`.
2. **Identifier** : cliquer « 🧪 Identifier cette zone » sur le canal 0 → les
   LED de la carte (et les éventuels rubans 12 V) doivent passer en **rouge
   fixe 8 s**, puis revenir à l'état de référence. Refaire sur le canal 1 →
   seul le ruban ARGB Gen2 doit rougir.
   - Si canal 0 et canal 1 s'allument ensemble : la numérotation des canaux
     est différente de celle attendue (firmware `AULA3-AR32` vs autre) →
     voir `ballistix/aura.py:_wire_zones`.
3. **Mode Statique + couleur par zone** : régler une couleur sur le canal 0,
   une autre sur le canal 1 → chaque zone prend SA couleur.
4. **Mode Arc-en-ciel** : les zones passent en arc-en-ciel et les contrôles
   de zone sont grisés avec l'explication (limite n°2). Revenir en Statique →
   les couleurs par zone reviennent.
5. **Débrancher/rebrancher l'alimentation** (ou `docker restart bxrgb`) : au
   démarrage, le daemon ré-applique la référence (1 à 3 trames) — l'effet
   d'usine « rainbow permanent » ne doit pas revenir.
6. **Save / Cancel** : modifier un réglage → badge « dirty » (ex.
   « Aura : mode Statique → Respiration ») → « 💾 Enregistrer » → F5 : aucun
   faux dirty, l'onglet retrouve l'état enregistré. « ↩ Annuler » ré-applique
   la référence au contrôleur.
7. **NVRAM** (option explicite) : cocher « Écrire aussi en NVRAM » puis
   Enregistrer → la trame `EC 3F 55` part au commit. À n'utiliser qu'en cas
   de besoin (usure de la flash du contrôleur).

## 4. Points non établis (TODO assumés)

- **Signification exacte du commit NVRAM** : la paire « effet de mise hors
  tension » (drapeau offset 4 = 1) + `EC 3F 55` est celle du driver de
  référence (OpenRGB), mais la répartition « persisté / volatil » n'est pas
  documentée par le vendeur. À vérifier : après un commit, couper
  l'alimentation quelques secondes et regarder ce que la carte réaffiche.
- **Trame d'init « gen1 » `EC 52 53 00 01`** (envoyée une fois par nœud élu,
  cf. `SEND_GEN1_INIT`) : provenance OpenRGB, documentée « inoffensive » mais
  de sens inconnu. Si un effet indésirable apparaît, la désactiver.
- **Vitesse / luminosité** : aucun champ identifié dans la trame `EC 35`
  (au-delà de l'offset 5). À sonder si besoin avant d'implémenter.
- **Numérotation des canaux** : la règle `AULA3-AR32` (ARGB i = canal i,
  carte = dernier canal) est appliquée telle quelle ; sur un X570 elle ne
  devrait pas s'appliquer (carte = canal 0, ARGB = canal i+1). À confirmer
  avec le test d'identification.
- **Mode direct (par LED)** : non retenu (une trame par réglage, aucune
  boucle). `EC 40` reste implémentable si un jour nécessaire.
