# Architecture logicielle de `pt_api`

Vue d’ensemble de la v1.7.1. Voir [README.md](README.md) pour le contrat public et [pt_format_specs.md](pt_format_specs.md) pour les structures binaires, les profils et le catalogue des erreurs.

## Objectif et périmètre

`pt_api` est une bibliothèque Python autonome qui lit et modifie des sessions Pro Tools `.ptx` sans Pro Tools, SDK ou service externe. Elle travaille sur des sessions existantes, conserve les données binaires qu'elle ne comprend pas et refuse les dispositions ambiguës plutôt que de les réécrire par supposition.

Les garde-fous portent sur les invariants du schéma, pas sur les valeurs particulières des exemples d'audit. Un nom, une position ou une valeur peuvent varier dans leurs bornes documentées; une géométrie inconnue ne devient pas éditable par analogie.

- Langage : Python 3.8 ou plus récent.
- Dépendances d'exécution : bibliothèque standard uniquement.
- Distribution : module unique `pt_api.py`, empaqueté par `pyproject.toml`.
- Licence de la distribution source courante : **LGPL-2.1-or-later**; LICENSE/COPYING contiennent les textes, NOTICE.md les crédits et la notice de modification. ptformat a servi de référence/inspiration initiale; ce changement de licence ne modifie pas l'architecture ou les profils binaires et ne remplace pas la revue de provenance en cours.
- Interface : API Python; le petit point d'entrée CLI sert seulement au test load/save.

## Organisation du dépôt

| Élément | Responsabilité |
|---|---|
| `pt_api.py` | Chiffrement, parsing, modèle mémoire, lecture, mutations et sauvegarde. |
| `tests/` | Tests unitaires des formats validés, des opérations et des chemins d'erreur. |
| `README.md` | Contrat public : fonctionnalités, signatures et limitations. |
| `pt_format_specs.md` | Bible technique : structures PTX exactes et catalogue d'erreurs. |
| `architecture.md` | Vue d'ensemble des composants et de leurs interactions. |
| `changelog.md` | Historique des changements publiés et non publiés. |
| `handoff.md` | Guide de reprise versionné pour la prochaine révision. |

## Flux principal

```text
Fichier PTX chiffré
    → validation de l'enveloppe et déchiffrement XOR
    → parsing en arbre PTBlock
    → validation structurelle de la session
    → lectures ou mutations via ProToolsSession
    → éventuellement, clonage atomique d'un WAV et nouvelle identité BWF/PTX
    → sérialisation et relocalisation des pointeurs
    → rechiffrement et remplacement atomique du fichier cible
```

Le chargement produit un modèle mémoire déchiffré. Les opérations ordinaires modifient seulement ce modèle jusqu'à l'appel explicite à `save()`. Le relink physique est l'exception : il installe d'abord un clone WAV atomique — éventuellement avec le chunk PCM `data` d'un rendu strictement compatible — puis l'appelant sauvegarde séparément le PTX; cette frontière est explicite dans le contrat public.

Le builder de session audio constitue un second flux de haut niveau, volontairement étroit mais indépendant de l'application cliente :

```text
template.ptx + manifeste ordonné de WAV/pistes
    → validation complète du template, des descripteurs et des WAV
    → conservation de l'ordre fourni par le client
    → remplacement/clonage du média-prototype et des définitions de clips
    → spotting BWF ou explicite, ordre chronologique avec priorités d'overlap conservées
    → copie byte-for-byte des WAV dans Audio Files
    → sauvegarde puis rechargement sémantique du PTX temporaire
    → renommage atomique du dossier de session complet
```

Contrairement au relink, `build_audio_session()` possède toute la transaction de livraison. Le dossier cible doit être absent; un échec supprime uniquement le répertoire temporaire créé par la fonction et ne publie aucun résultat partiel.

## Composants principaux

### Entrées/sorties et chiffrement

Les fonctions de chiffrement valident l'en-tête PTX, transforment une copie des données et préservent le tampon de l'appelant. Les chemins `str` et `os.PathLike` textuels sont normalisés; les erreurs système gardent leur type natif. Les deux flux utilisent un fichier temporaire voisin : `os.replace()` pour la sauvegarde PTX et `_publish_new_wave()` pour un nouveau WAV, sans écrasement d'un nom concurrent.

### `PTBlock` et parseur

`PTBlock` représente un bloc binaire, ses données brutes et ses enfants. Le parseur conserve dans l'ordre les blocs reconnus et les segments opaques. La profondeur, les cycles, les tailles et l'unicité des offsets sont bornés afin qu'un fichier mal formé produise une erreur contrôlée.

Le parseur distingue les blocs plats, les préfixes de comptage, les champs de longueur variable et les enfants structurels selon leur contexte. Un octet de valeur 90 dans un compteur, un nom, un UUID, un horodatage ou une carte musicale n'est pas à lui seul une signature de bloc.

### `TimecodeEngine`

`TimecodeEngine` centralise les conversions entre échantillons, positions et durées. Il utilise la fréquence et la cadence réellement lues dans la session; aucune valeur temporelle par défaut n'est injectée silencieusement.

Les 19 cadences sont sélectionnées par l'enum exact de la session. Le calcul utilise des rapports entiers et distingue positions et durées, notamment en Drop Frame. Un profil de création peut rester plus étroit que le moteur de conversion.

`get_session_start()` et `set_session_start()` contrôlent séparément les deux copies de l’origine de session, en images. Cette métadonnée n’est pas un décalage global injecté dans les conversions : seul le lecteur vidéo l’ajoute explicitement aux placements. Les positions audio et de marqueurs conservent leur référentiel.

### `ProToolsSession` et identités

La session possède les octets déchiffrés, le chemin du fichier, l'arbre ordonné, les métadonnées temporelles et la liste des blocs supprimés. Les méthodes consultent l'arbre **courant** : après une modification en mémoire, le cache du fichier initial n'est plus une source d'autorité pour les noms, index ou positions.

- **Pistes.** `_validated_main_playlist_records()` vérifie la structure avant résolution des noms. Pour les playlists anonymes compatibles, les descripteurs de canaux, métadonnées, miroirs UI et identités des slots doivent concorder. Un profil ancien peut inclure des slots MIDI après les slots Audio. Ils sont contrôlés mais ne deviennent pas des canaux Audio. `fill_anonymous_playlist_names()` matérialise les noms séparément sur les profils éditables. Un dossier UI n'est pas une playlist audio. Le renommage et la visibilité utilisent les slots existants; `delete_tracks()` compacte les miroirs d'un pool vide vérifié et garde au moins une piste. Le profil compact de suppression exige en plus des pistes mono nommées, sans slots MIDI, et des états interchangeables. Il ne réutilise pas les deux ordinaux du descripteur long.
- **Événements.** Les ID audio, les index de fondus et les macros de Clip Groups sont trois espaces distincts. Les lecteurs séparent définition et occurrence. `_audio_placements()` applique notamment le déplacement Sync Point avant la résolution des bords. Les fondus placés doivent avoir une géométrie valide; la lecture tolère les géométries inutilisées. Les ajouts exigent un bord audio unique et un dictionnaire cohérent. Une lecture réussie d'un profil compact ne l'autorise pas en écriture.
- **Groupes.** `get_timeline_clip_groups()` conserve les placements répétés. Le profil avec audio réutilise un prototype; le profil vide s'appuie sur les listes natives d'une session compatible. Les deux maintiennent ensemble les définitions, les playlists internes, les métadonnées et les macros. Dissoudre un groupe simple ne supprime pas une piste.
- **Marqueurs.** Les règles ont leur propre catalogue. L’ajout choisit un point à une ou deux propriétés et synchronise le drapeau de population comme la suppression sur la règle zéro. Le décodage des deux copies du commentaire est commun aux points simples et aux banques lisibles, plus riches. La modification de couleur cible uniquement le premier des deux blocs de couleur par index unique.

### Montage et médias

Une définition audio, son média physique et son événement sur la timeline ont des identités distinctes. Un split crée deux définitions, pas deux fichiers. Un trim par montant crée une définition et change le placement; le trim en place modifie le profil compact déjà présent. `keep_clip_regions()` prépare ensemble les plages retenues et leurs événements. `delete_clip()` retire le placement pris en charge sans purger sa définition ni son média. `move_clip_samples()` choisit une occurrence sans renommer la définition, tandis que `make_clip_names_unique()` prépare les renommages du catalogue sans changer les placements.

Les graphes de chemins et les entrées de volumes décrivent les références enregistrées, pas le système de fichiers de la machine. Le lecteur vidéo suit les événements des playlists principales vers les définitions de régions vidéo. Un rapprochement par nom sert à l’affichage, jamais au relink. Les validations d’écriture des catalogues audio restent distinctes de ces lecteurs.

`_virtual_clip_definitions()` centralise la création des sous-clips et fragments. Elle conserve les liens média et gain, renouvelle les UUID et adapte les champs temporels à l'opération. Avant d'agrandir le catalogue, `_check_new_audio_ids()` empêche qu'un nouvel ordinal active un événement audio orphelin sur une playlist visible ou cachée. Seul le relink possède une purge transactionnelle des orphelins de la timeline principale.

`get_relink_write_status()` et `relink_clip()` partagent la validation du profil de référence, du catalogue, des deux index média, de l'en-tête et du calcul des timestamps. Le précontrôle est en lecture seule et conservateur sur les en-têtes variables. Il ne valide pas un futur WAV. Le relink clone un média et vise un seul placement; `import_audio()` référence un fichier PCM24 existant sous `Audio Files`, sans copie ni conversion. Le builder float est un troisième flux distinct.

### Tempo et mesure

Le moteur musical est distinct du timecode SMPTE. `_musical_map_blocks()` contrôle les cartes imbriquées et leurs copies racine. Les lecteurs refusent les conflits; l'édition à 44,1 ou 48 kHz exige deux copies natives et les synchronise. Les pulsations différentes de la noire conservent leurs unités et positions. Les conversions intègrent les intervalles de tempo avec `Fraction` sans garder l'historique des sommes et arrondissent une seule fois. Les positions sont relatives à l'origine musicale, sans modification du transport ou des clips.

### MIDI et mixeur

Les playlists MIDI relient chaque placement à une définition, puis à sa séquence de notes. Les temps source conservent leur unité native. La seule édition MIDI touche la hauteur d'une note identifiée sans partage, sans recréer ses données auxiliaires.

`_Mixer` associe l'identité binaire au nom actuel de la piste et distingue sortie principale, Sends et Inserts. Il résout les catalogues de plugins et de bus par leurs propres clés. Les éditions préparent des changements de taille fixe : point de courbe, copie d'une table de contrôles compatible, pré/post, niveau statique ou coordonnées spatiales et leurs miroirs. Les autres états propriétaires restent opaques.

### Gain, automation et sorties

- **Clip Gain** : dictionnaire de records de longueur variable. Les liens sont vérifiés depuis la structure de chaque définition, y compris la copie d'identité du profil compact. Un ordinal Audio facultatif permet de distinguer les homonymes sans remplacer le contrôle du nom. La lecture expose des nœuds en coordonnées du média source. Les deux éditeurs utilisent `_replace_clip_gain_record()` : réutiliser un record identique, remplacer une cible non partagée ou isoler la modification par ajout. Le setter statique n'aplatit jamais une courbe.
- **Volume et pan** : résolution des identités, de l'état principal et des lanes existantes, puis validation des nœuds. Volume mono/stéréo partagé par piste; panoramique par canal sur les profils vérifiés. Le pan statique n'écrase pas d'automation. `add_volume_node()` conserve son interface timecode et fait la jointure par identité via `_Mixer` quand le catalogue existe. Il isole la lane principale des Sends et partage le décodeur et le sérialiseur de `set_volume_automation()`.
- **Routing** : le descripteur de sortie principale est corroboré par le catalogue de bus. La réaffectation réutilise un code existant ou une calibration cohérente. Les transitions mono/stéréo vérifient également les conteneurs de pan et, pour une suppression, les pointeurs.

### Builder de session audio

`build_audio_session()` est une façade de module au-dessus de `ProToolsSession`. Elle n'est pas un moteur général de création de sessions : elle exige un modèle natif 48 kHz/23,976 avec au moins une playlist visible, aucun événement de timeline visible ou caché et un média-prototype importé. Les helpers privés inspectent le RIFF/BWF, valident le manifeste ordonné, réécrivent le catalogue `0x1004`/`0x103a`, les entrées `0x1003`, les définitions `0x2629` et les événements `0x1050`, puis utilisent le pipeline `save()` existant.

Le profil d'écriture est choisi une seule fois depuis le prototype du template, avant toute validation de WAV : `native_float_15_142` (parent 15/142, durée UInt24) ou `native_float_31_151_u32` (parent 31/151, durée UInt32). Les octets non possédés par le writer restent ceux du prototype. `ProToolsSession.validate_audio_import_template()` expose ce diagnostic sans mutation et retourne le profil ainsi que les pistes visibles; les applications clientes n'ont donc pas à appeler les validateurs privés.

La séparation des responsabilités est stricte :

- le client décide de l'ordre du manifeste/catalogues/IDs, de la piste cible, du nom de clip et, facultativement, du filename livré; le builder écrit séparément les événements chronologiquement;
- le BWF décide de la référence média et du timestamp de placement par défaut;
- un override explicite décide uniquement du timestamp de l'événement, sans falsifier la référence BWF;
- le chunk `data` décide de la durée;
- l'UMID BWF décide de l'identité média PTX;
- le template fournit exclusivement les structures opaques et constantes déjà produites par Pro Tools.

Les WAV livrés ne sont jamais réencodés ni enrichis par l'API. Ils sont copiés tels quels; les blocs `DGDA`, `minf` et `regn` ajoutés par Pro Tools ne sont pas reproduits par supposition.

L'ordre des catalogues est celui du manifeste. Le tri chronologique stable des placements est indépendant : `_chronological_audio_import_placements()` refuse une inversion de priorité entre clips qui se chevauchent. `_validate_generated_audio_session()` contrôle l'ordre physique après rechargement, car un lecteur triant ses résultats pourrait masquer une erreur. Les deux enregistrements fixes d'identité et de lien média sont réassemblés si nécessaire avant leur comparaison.

## Modèle de modification

Les mutations suivent trois règles générales :

1. **Ciblage déterministe** : un nom ou placement ambigu est refusé; les espaces d'IDs audio, fade et Clip Group restent séparés.
2. **Préservation binaire** : les zones inconnues et segments bruts sont conservés; aucun padding ou bloc n'est inventé hors d'un modèle validé.
3. **Transaction contrôlée** : une opération composée sauvegarde l'arbre courant et le restaure entièrement si une étape échoue. Le relink supprime aussi son fichier temporaire; après son remplacement final réussi, le nouveau WAV appartient toutefois à l'appelant même si la sauvegarde PTX ultérieure échoue.

Un bloc existant conserve son `original_offset`, utilisé pour relocaliser les pointeurs. Une nouvelle copie reçoit un offset neuf. Une suppression réelle enregistre d'abord tous les offsets descendants afin que les références correspondantes soient retirées proprement.

## Sauvegarde

La sauvegarde suit quatre responsabilités logiques :

1. Calculer la nouvelle position de chaque bloc existant.
2. Purger et relocaliser la table globale des pointeurs.
3. Mettre à jour le pointeur initial vers cette table.
4. Sérialiser, rechiffrer et remplacer atomiquement la destination.

`_PointerTable` décode les groupes, chemins et vecteurs de la table native. La suppression se décide sur les anciennes adresses avant leur déplacement. Les compteurs ne sont pas des adresses. Une table historique reconnue comme endommagée ne permet qu'une copie inchangée.

Avant l'écriture, les invariants structurels et temporels sont revalidés. Après succès, les données, offsets et chemin de l'objet courant correspondent au fichier sauvegardé. En cas d'échec, l'état mémoire et l'ancienne destination sont préservés.

## Invariants architecturaux

- Les payloads métier sont actuellement pris en charge uniquement en little-endian.
- Les structures racines essentielles doivent être uniques, correctement ordonnées et cohérentes.
- Les compteurs doivent correspondre au nombre réel de blocs ou d'enregistrements.
- Les données opaques sont conservées byte-for-byte.
- Les offsets existants ne sont jamais effacés globalement.
- Une suppression de piste ne retire des métadonnées `0x0002` non standard que lorsque leur groupe natif exact a été validé; toute autre disposition est refusée.
- Les nouvelles fonctions doivent réutiliser les validateurs et mécanismes transactionnels communs.
- La bibliothèque n'écrit pas dans `stdout`; les diagnostics facultatifs passent par le logger `pt_api`.
- Toute nouvelle disposition binaire doit être confirmée par une session Pro Tools de référence avant d'être déclarée prise en charge.
- L'écriture de Clip Groups reste fondée sur des profils natifs stricts : conserver l'origine opaque de la playlist interne, les trois nouveaux enregistrements `0x0002` et le flag de macro visible documentés dans `pt_format_specs.md`; ne pas généraliser les profils audio-backed ou vides aux groupes multi-composants ou imbriqués sans une nouvelle paire native.
- Le builder audio doit rester limité au template et au WAV float validés; élargir les largeurs, formats, fréquences ou cadences exige de nouvelles références natives.

## Validation et évolution

Les tests autonomes couvrent les structures, les cas limites et les erreurs sans dépendre d'une installation Pro Tools. Les références privées, lorsqu'elles sont disponibles, ajoutent des comparaisons natives et des cycles de sauvegarde. Une relecture par l'API ne prouve pas à elle seule que Pro Tools accepte un nouveau profil d'écriture.

Une révision qui change le format, une fonctionnalité ou une limitation doit mettre à jour conjointement :

- le code et ses tests;
- `pt_format_specs.md` pour le comportement binaire;
- `README.md` pour le contrat public;
- `changelog.md` pour l'historique;
- `architecture.md` seulement si les composants ou le flux global changent;
- `handoff.md` pour l'état opérationnel de la prochaine reprise.

Le workflow [tests.yml](.github/workflows/tests.yml) exécute la suite sur Windows et Linux. `MANIFEST.in` limite le contenu distribué. `scripts/check_distribution.py` confronte le module à la source, vérifie version, identité normalisée du projet, notices et absence de dépendances ou de médias privés dans les archives wheel et sdist.

`scripts/audit_ptx_corpus.py` complète la suite sur des sessions locales dédupliquées. Il distingue les opérations refusées des erreurs, vérifie les liens et compare les sauvegardes temporaires aux octets d'origine. Il ne lance pas Pro Tools.
