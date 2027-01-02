# Journal des modifications

Intégration Home Assistant `marstek_local_api` (API locale UDP des batteries Marstek Venus),
version modifiée à partir de jaapp/ha-marstek-local-api 1.2.0.rc7.
Format inspiré de [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/).

## [1.3.2] — 31/12/2026 — redémarrage sans relire `Bat.GetStatus`

### Corrigé
- Un redémarrage de Home Assistant ou un rechargement envoyait `Bat.GetStatus` à toutes les batteries en
  même temps, au risque d'en bloquer plusieurs. Les dernières valeurs (température, autorisations,
  capacité nominale) sont désormais gardées avec leur date dans le fichier des compteurs : rien n'est relu
  avant une heure.
- Sans valeurs gardées (premier démarrage de cette version, ou arrêt trop long), la lecture se fait hors
  du premier relevé, à 1, 3 puis 5 minutes pour trois batteries relevées toutes les 120 s.
- Lectures horaires décalées d'une batterie à l'autre d'un intervalle de relevé, sans qu'aucune n'en
  attende une autre. `request_data_sync` lit toujours tout de suite.

### Publication
- `README.md`, `hacs.json` : l'intégration peut s'installer depuis ce dépôt par le Marketplace (ex-HACS).

## [1.3.2, suite] — remplacer une batterie

### Ajouté
- Options, « Remplacer une batterie » : on choisit la batterie remplacée, puis l'adresse de la nouvelle
  (par défaut l'adresse actuelle, où la nouvelle batterie répond peut-être déjà). La nouvelle batterie
  prend la place de l'ancienne : `entity_id`, `device_id`, noms, pièces, étiquettes, entités désactivées,
  historique, options et automatisations sont conservés, pour les batteries comme pour « Marstek System ».
  Aussi pour une entrée à une seule batterie.
- Totaux « Marstek System » sans saut : les dernières valeurs de l'ancienne batterie sont oubliées, la
  nouvelle part de ses propres compteurs et n'ajoute que ce qu'elle mesure ensuite.
- Tout ou rien, un seul rechargement. Refus sans aucune modification si la nouvelle batterie ne répond pas,
  ne donne pas de MAC, est déjà configurée, est la même que l'ancienne, ou si Home Assistant a encore un
  appareil ou des entités à son nom (à supprimer d'abord).

### Modifié
- L'alerte d'identité et le refus de « Modifier l'IP » renvoient vers « Remplacer une batterie ». L'alerte
  est effacée par le remplacement.

### À savoir
- Les compteurs d'énergie propres à la batterie deviennent ceux de la nouvelle : s'ils sont plus bas, Home
  Assistant y voit une remise à zéro.
- Sans nom choisi, le nom par défaut suit les 4 derniers caractères de la nouvelle MAC ; les `entity_id`
  ne changent pas.

## [1.3.2, suite] — découpage des fonctions longues

- Sans changement de comportement : `_send_command_locked` (envoi d'une commande), `_read_categories`,
  `_update_device_version` et `async_setup_services` sont découpées. Plus aucune fonction au-dessus de
  10 branches, ce que les tests automatiques vérifient désormais.

## [1.3.2, suite] — configuration, services et tests automatiques (lot 4)

### Corrigé
- Une batterie déjà configurée (seule ou dans un système) est reconnue par sa MAC Bluetooth ou Wi-Fi,
  sinon par son adresse, dans toutes les entrées : plus de doublon par la découverte, la saisie
  manuelle, le DHCP ou les options.
- DHCP : la nouvelle adresse d'une batterie est enregistrée, y compris dans une entrée à plusieurs
  batteries ; aucune requête envoyée à une batterie connue dont l'adresse n'a pas changé.
- « Déjà configurée » et « configuration en cours » affichés au lieu de « erreur inattendue » ; une
  carte de découverte en attente ne bloque plus l'ajout par l'utilisateur.
- Adresses échangées par le routeur entre deux batteries : réparables par « Modifier l'IP ».
- Saisie manuelle : hôte obligatoire, port vérifié.
- Services toujours enregistrés : une commande pendant un rechargement reçoit un message clair.
  `request_data_sync` signale une entrée inconnue.
- Créneaux manuels : arrêt à la première absence de réponse (moins de 30 s au lieu de 3 min).
- Alerte d'identité effacée avec la batterie ou l'entrée.

### Modifié
- Menu des options traduit (français, anglais). Les textes d'ajout et de retrait préviennent que les
  totaux « Marstek System » sont recréés sous de nouvelles entités.

### Ajouté
- Tests du parcours de configuration et des options ; CI GitHub (pyflakes, pytest) sur Home Assistant
  2026.2.3 et 2026.12.2.

## [1.3.1] — 28/12/2026 — `Bat.GetStatus` une fois par heure

### Pourquoi
Sur l'installation suivie, le 28/12, `Bat.GetStatus` envoyée seule est suivie d'un silence d'environ 40 s 14 fois sur 53
sur la Bureau et 8 fois sur 53 sur la Salon, contre moins de 1 % pour toutes les autres requêtes.

### Modifié
- `Bat.GetStatus` au palier lent : tous les 30 relevés, au plus une fois par heure (avant : 10 min).
  Température et autorisations de charge et de décharge ont donc jusqu'à une heure de retard.
- « Remaining capacity » et son total : état de charge × capacité nominale, à chaque relevé. Écart mesuré
  sur trois jours : 20 à 23 Wh en moyenne, 81 Wh au plus.

### Ajouté
- Ordre de charge ou de décharge accepté mais sans puissance, la batterie étant toujours en Passif :
  `Bat.GetStatus` est lue à la mi-intervalle suivante, pour savoir si la charge ou la décharge est
  interdite. Une fois par arrêt, et au plus toutes les 10 min.

## [1.3.0] — 28/12/2026 — charge réduite et anomalies restantes (lot 3)

Spécification : `docs/lot3-charge-reduite.md`.

### Modifié — relevés
- Une requête à la fois : à chaque échéance `ES.GetStatus` seul, puis, à mi-intervalle, au plus une
  autre lecture, celle dont la dernière tentative est la plus ancienne parmi celles à faire. Rafale
  seulement au premier relevé et sur demande (`request_data_sync`, `update_entity`).
- `Bat.GetStatus` tous les 5 relevés (à chaque relevé, à mi-intervalle, si `ES.GetStatus` ne donne pas
  l'état de charge) ; modèle, Wi-Fi et Bluetooth tous les 30 relevés. Jamais plus
  souvent que toutes les 10 min et toutes les heures : réduire l'intervalle n'accélère que `ES.GetStatus`.
- État de charge pris dans `ES.GetStatus`, sinon dans `Bat.GetStatus` : une seule fonction pour les
  capteurs, les agrégats et l'événement de changement de mode. Capacité nominale : dernière valeur valide.
- Rafale abandonnée à la première lecture sans réponse (une réponse en erreur n'est pas un silence).
- Mode relu tous les 5 relevés pour tous les firmwares (annule la fonction C du lot 2), et tout de suite
  quand la puissance au réseau contredit la commande Passif ou que sa durée est écoulée. La lecture à
  mi-intervalle est alors sautée une fois. Une batterie pleine à qui l'on demande de charger ne provoque
  qu'une relecture, et ses autres valeurs restent fraîches. Relecture après une commande conservée, sans la règle des 20 s.

### Corrigé
- Une réponse en erreur JSON-RPC ferme le disjoncteur et rend la batterie joignable. Trame illisible ou
  résultat d'un type inattendu : ignorés (la trame est réémise), sans exception perdue.
- Une batterie dont le socket ne s'ouvre pas au démarrage garde ses entités ; les `unique_id` du système
  ne dépendent plus que des batteries configurées.
- « Power in », « Power out », « Charging enabled », « Discharging enabled » : inconnus si la donnée manque.
- Renommer une batterie : nom dans son propre champ, plus effacé par le modèle annoncé.
- Horloge système reculée : les lectures continuent.

- Relecture indépendante : ordre répété chaque minute qui masquait une batterie hors commande ; ordre
  appliqué après 30 s (abandonné à 27 s) ; ordres bloqués au réveil d'une batterie par une rafale de relectures du mode ; total du système augmenté de tout le compteur d'une batterie
  revenue 1 Wh en arrière ; batterie muette gardée dans les moyennes du système ; compteurs effacés si
  leur fichier était illisible ; lectures bloquées par un mode sans réponse ; sonde de reprise repoussée
  par des ordres sans réponse ; « CT connected » et « Bluetooth connected » inconnus si la donnée manque ;
  « Power » n'affiche plus −0.

### Ajouté
- Simulation d'une journée (trois batteries, pertes, silences, ordres, rechargements) dans les tests.
- Version 1.3.0 dans le manifest, liens vers ce dépôt.
- Suppression du fichier des compteurs avec l'entrée ; suppression possible d'un appareil qui n'est plus
  une batterie configurée ni le système.

## [Lot 2] — 22/12/2026

Spécification : `docs/lot2-factorisation-parallelisme.md`.

### Modifié (fonction E — factorisation)
- Un seul chemin de code : une entrée à une batterie est traitée en mémoire comme une liste d'une
  batterie (pas de migration des données de l'entrée), un seul coordinateur système, une seule classe
  d'entité par plate-forme, un seul résolveur de batterie pour les services. `unique_id`, `entity_id`,
  noms et identifiants d'appareils inchangés (figés par `tests/test_identities.py`).
- Chaque entité de batterie écoute sa batterie : une commande de mode ou une relecture ne rafraîchit
  plus que les entités de cette batterie (et les agrégats). Moment des relevés inchangé.
- Diagnostics : un instantané par batterie avec l'état du disjoncteur, l'âge de la dernière lecture de
  chaque catégorie et la cadence mesurée ; adresses MAC, IP, passerelle, DNS, SSID et titre masqués.
- Entrée à une batterie : compteurs de la batterie (anti-recul) conservés au redémarrage et contrôle
  d'identité (réparation si une autre batterie répond à l'adresse), comme pour les entrées multiples.
- Modernisation : `entry.runtime_data`, descriptions d'entités figées, `config_entry` passé aux
  coordinateurs, `DhcpServiceInfo` depuis `helpers.service_info.dhcp`, code mort retiré.

### Modifié (fonction A — horloge et canal par batterie)
- Chaque batterie a sa propre horloge à cadence fixe : un relevé toutes les `scan_interval` secondes,
  de début à début. Si le relevé précédent n'est pas fini, l'échéance est sautée (journal DEBUG), jamais
  empilée. Chaque batterie publie dès sa réponse ; une batterie lente ou muette ne retarde plus les
  autres. Le coordinateur système ne relève plus rien : il recalcule les agrégats à chaque publication
  d'une batterie, avec les dernières valeurs fraîches des autres.
- Plus de départ décalé ni de délai aléatoire avant un relevé.
- Démarrage : l'installation n'attend plus aucune batterie ; les entités sont créées tout de suite et
  chaque batterie fait son premier relevé en tâche de fond (court : 5 s, un essai). Modèle et firmware
  viennent de la configuration jusqu'au premier `Marstek.GetDevice`. Les compteurs sauvegardés sont
  chargés avant toute publication.
- Abandon rapide : si `ES.GetStatus` ne répond pas, le reste du relevé de cette batterie est abandonné
  pour ce cycle.
- `request_data_sync` : relevé complet immédiat de chaque batterie visée, en parallèle, sans décaler
  les horloges. Demandé pendant un relevé, il le complète (toutes les catégories restantes) puis lance
  un relevé complet aussitôt après.
- Sauvegarde des compteurs : au plus une écriture par minute, jamais repoussée par les publications
  (avant : après chaque cycle commun).
- Diagnostics : cadence réelle mesurée par batterie de début à début des relevés de son horloge (pour
  les diagnostics seulement). La fraîcheur des valeurs et la joignabilité se calculent sur
  `scan_interval`, l'horloge étant à cadence fixe : avant, la durée réelle du cycle, qui restait gonflée
  ~20 min après une coupure (une 2ᵉ coupure n'était vue qu'au bout de 16 min au lieu de 6).
- Une réponse à `ES.SetMode` (acceptée, refusée ou tardive) rend la batterie joignable tout de suite.
- Registre des appareils : API de Home Assistant 2026.12 (`config_entry_id`,
  `async_get_device_by_identifier`) avec repli pour 2026.2 ; plus d'appel déprécié (supprimés en 2027).
  Tests passés sur Home Assistant 2026.2.3 (Python 3.13) et 2026.12.2 (Python 3.14).
- `homeassistant.update_entity` sur une entité de batterie relève cette batterie (disjoncteur respecté,
  jamais deux relevés simultanés) et ne notifie rien si un relevé est déjà en cours.
- `request_data_sync` avec `device_id` d'une batterie ne relève que cette batterie (l'appareil
  « Marstek System » relève toutes les batteries de son entrée). Demandé pendant un relevé, la passe
  suivante ne relit que ce qui avait été lu avant la demande (`ES.GetMode` jamais lu deux fois).
- Totaux d'énergie du système : compteurs écrits au déchargement (rechargement, arrêt) en plus de
  l'écriture différée d'une minute ; après un démarrage, les totaux restent inconnus tant que chaque
  batterie n'a pas répondu une fois (ou 30 min), pour ne jamais publier un total sauvegardé en retard
  (coupure brutale) puis le voir « reculer ».
- Après déchargement, plus aucun relevé, publication, relecture du mode ni sauvegarde (toutes les tâches
  de fond d'une batterie passent par un seul mécanisme, annulé au déchargement).
- Entités système : état écrit seulement quand leurs valeurs changent (une commande de mode ne réécrit
  plus les ~15 capteurs système).
- Disjoncteur : avec l'abandon rapide, une batterie muette compte un échec par relevé (et non plus un
  par requête) ; il s'ouvre donc après `max_failures` relevés (6 min par défaut au lieu de quelques
  secondes). Comme l'essai de reprise a lieu toutes les 60 s et les relevés toutes les 120 s, chaque
  relevé sert d'essai : une batterie muette coûte une fenêtre `ES.GetStatus` de 6 s (3 trames) par
  relevé. Seuil inchangé : cette charge est faible et la batterie est revue dès sa première réponse.
  Avec S.I.M.B.A qui commande chaque minute, ce sont en pratique ses commandes (3 trames en 12 s en
  mode dégradé) qui servent d'essai de reprise : chacune rouvre la fenêtre de 60 s, les relevés de
  l'horloge tombent dedans et sont sautés (0 `ES.GetStatus` en 32 min de coupure simulée). La batterie
  est revue dès qu'elle répond à une commande (joignable aussitôt) ou à un relevé.

### Modifié (fonction B — réémission rapide)
- Dans une fenêtre d'attente, la même trame (même identifiant de message) est réémise toutes les 2 s
  (`RESEND_INTERVAL`) tant qu'aucune réponse n'est arrivée ; la première réponse termine la commande,
  les réponses en double (même tardives, pendant la commande suivante) sont ignorées et comptées.
  Une trame perdue coûte 2 s au lieu d'environ 8 s.
- Lectures : une fenêtre de 6 s (envois à 0, 2 et 4 s) au lieu de 2 essais de 6 s avec pause.
  Premier relevé d'une batterie : une fenêtre de 5 s. Changement de mode : 2 fenêtres de 12 s (au lieu
  de 3), avec réémission toutes les 2 s et pause entre les deux.
- `request_delay` s'applique entre deux commandes différentes (pas entre réémissions) ; une batterie ne
  reçoit jamais deux trames à moins de 2 s, y compris un changement de mode juste après une lecture.
- Statistiques par commande : réémissions, réponses en double, latence depuis le premier envoi ;
  `es_/bat_resend_total` et `es_/bat_duplicate_total` dans les diagnostics.
- Effets : une batterie muette abandonne son relevé après 6 s (au lieu d'environ 14 s) ; un
  `request_data_sync` visant une batterie muette dure d'autant moins ; un échec compte toujours une
  fois par commande pour le disjoncteur.
- Batterie muette (disjoncteur ouvert ou en essai de reprise) : un changement de mode se fait en une
  seule fenêtre de 12 s avec une trame toutes les 4 s (`RESEND_INTERVAL_DEGRADED`), au lieu de 12 trames
  en 23,5 s ; erreur « did not answer » si rien ne répond ; une réponse referme le disjoncteur.
- Réponse tardive (arrivée après l'échec de la commande) : comptée à part (`late_responses`,
  `*_late_total`) ; pour `ES.SetMode`, ligne INFO « Late answer to ES.SetMode… » et relecture du mode
  si la batterie l'a appliqué (la commande annoncée « sans réponse » est retenue), ou « Late refusal of
  ES.SetMode… » si elle l'a refusé (`set_result` faux ou erreur : aucune commande retenue). Dans les
  deux cas la batterie redevient joignable.
- Une réponse en erreur JSON-RPC à `ES.SetMode` est un refus (« refused … : API error … »), plus
  « did not answer » : la batterie a répondu et redevient joignable.
- Une réponse arrivée pendant la pause entre deux fenêtres termine la commande sans nouvelle trame.
  Les datagrammes sans identifiant de message entier sont ignorés. Une commande interrompue par le
  déchargement ne compte pas d'échec au disjoncteur.
- Diagnostics : `total_attempts`, `*_request_total` et `*_success_rate` comptent désormais des
  fenêtres d'attente (une commande = 1 fenêtre, 2 pour `ES.SetMode`) et non plus des envois : ils ne
  sont pas comparables à ceux du lot 1. Les envois répétés sont dans `total_resends` / `*_resend_total`.
- L'écart minimal de 2 s entre deux trames concerne les clients des batteries de l'intégration, y
  compris au rechargement (dernière trame mémorisée par adresse, le nouveau client attend l'ancien) ;
  la découverte et la validation du formulaire de configuration utilisent leur propre client.
- Une commande en cours pendant un rechargement ou un arrêt reçoit une erreur distincte (« the Marstek
  integration is reloading or stopping … not sent or not confirmed ») au lieu de « did not answer ».

### Modifié (fonction C — mode lu à chaque relevé)
- `ES.GetMode` est lu à chaque relevé pour les batteries de firmware ≥ 150
  (`MODE_EVERY_CYCLE_MIN_FIRMWARE`) ; en dessous (V148, signalé sensible à cette lecture), il reste au
  palier moyen (~10 min). L'option `poll_mode` désactive toujours la lecture du mode. Le firmware pris
  en compte est celui connu au moment du relevé : une mise à jour 148 → 151 bascule sans redémarrage.
- Un retour spontané en Auto (application, cloud, firmware) est vu au relevé suivant (≤ 2 min au lieu de
  ≤ 10 min) si la batterie est encore en Auto à ce moment, avec l'événement
  `marstek_local_api_mode_changed` et la ligne « Mode change not commanded » ; avec un contrôleur qui
  renvoie Passif chaque minute, un épisode plus court peut passer entre deux relevés. Avec S.I.M.B.A
  qui renvoie Passif chaque minute à phase fixe, la probabilité de voir un retour spontané en Auto est
  faible (≈ décalage entre sa commande et le relevé / 120 s ; ~4 % dans la simulation).
- Un mode commandé reste attribué à Home Assistant à la première lecture qui suit la commande, même
  au-delà de 120 s (relevé abandonné, relecture sautée) : plus de faux « non commandé ».
- Option `poll_mode` désactivée : plus aucune relecture du mode, ni après une commande, ni après une
  réponse tardive à `ES.SetMode`. Après un retour de firmware 151 → 148, le mode reste lu à chaque
  relevé jusqu'à la lecture suivante de `Marstek.GetDevice` (≤ 20 min).
- Relecture après une commande : toujours seulement si le mode commandé diffère du dernier mode lu, et,
  quand le mode est lu à chaque relevé, seulement si le prochain relevé de l'horloge de la batterie est
  dans plus de 20 s (`MODE_READ_BACK_MIN_DELAY`).
- Coût : 24 lectures `ES.GetMode` de plus par heure et par batterie de firmware ≥ 150 (30 par heure au
  lieu de 6 avec un relevé toutes les 120 s), soit 48 de plus sur l'installation suivie (Bureau 151, Cellier 150).

### Ajouté / modifié (fonction D — disponibilité)
- Nouveau capteur binaire « Reachable » par batterie (`{mac}_reachable`, connectivité, catégorie
  diagnostic) : la batterie a répondu il y a moins de 2,5 périodes de relevé (sa cadence mesurée) ;
  attribut `circuit_breaker` (`closed` / `open` / `half_open`) ; les secondes depuis la dernière
  réponse restent le capteur « Last message received » (pas d'écriture d'état à chaque publication).
  Toujours disponible lui-même ; inconnu au démarrage tant que la batterie n'a pas répondu ni dépassé
  le seuil (pas de « off » à chaque redémarrage).
- Les entités de batterie (capteurs, capteurs binaires) deviennent indisponibles quand
  la batterie n'est pas joignable, au lieu de garder leur dernière valeur indéfiniment. La disponibilité
  est réévaluée à chaque échéance de l'horloge, même sans réponse : avec un relevé toutes les 120 s,
  une batterie muette passe indisponible au 3ᵉ relevé manqué (360 s après sa dernière réponse).
- Capteurs binaires : valeur inconnue quand leur catégorie est périmée, comme les capteurs. En
  particulier « CT connected » est inconnu en permanence si l'option `poll_em` est désactivée
  (`EM.GetStatus` n'est plus lu ; avant, il gardait sa dernière valeur).
- Exceptions : les compteurs d'énergie (`total_increasing`) restent disponibles avec leur dernière valeur
  valide dès que la batterie a répondu une fois depuis le démarrage (indisponibles avant : jamais de
  valeur en retard) ; « Last message received » et « Reachable » restent disponibles.
- Entités système : disponibles tant qu'au moins une batterie est joignable ; leurs compteurs d'énergie
  gardent leur dernière valeur quand aucune ne répond (pas de trou dans le tableau Énergie), avec la
  règle de démarrage des totaux.
- Réponse tardive à `ES.SetMode` : la commande est retenue, le changement de mode lu ensuite est
  « commandé ». Une commande non confirmée n'est attribuée que jusqu'à l'horizon de fraîcheur du mode
  (2,5 périodes du palier moyen, 25 min avec 120 s).
- Les services (`set_passive_mode`, créneaux) et les boutons de mode ne dépendent pas de la
  disponibilité : ils continuent d'essayer une batterie injoignable (fenêtre dégradée de la fonction B)
  et remontent l'erreur « did not answer » si rien ne répond. Les boutons restent disponibles car Home
  Assistant ignorerait sans erreur un appui (`button.press`) sur une entité indisponible.

### À savoir pour la mise à jour (lot 2)
- Une nouvelle entité par batterie : `binary_sensor.<appareil>_reachable`. Les `unique_id`, `entity_id`
  et appareils existants sont inchangés (`tests/test_identities.py`).
- Les automatisations qui lisent une entité de batterie doivent accepter l'état `unavailable` quand la
  batterie ne répond plus.

## [Lot 1 — corrections sûres] — 22/12/2026

Déployé le 22/12/2026 à 14 h 45 sur l'installation de référence (Home Assistant 2026.12.2,
3 × Venus E 3.0, firmwares 148 / 150 / 151). Spécification : `docs/lot1-corrections-sures.md`.
Testé contre Home Assistant 2026.2.3 (67 tests).

### Ajouté
- Événement `marstek_local_api_mode_changed`, émis à chaque changement du mode lu sur une batterie
  (sauf au premier mode lu après le démarrage). Données : `device_mac`, `host`, `from_mode`, `to_mode`,
  `commanded` (mode demandé par Home Assistant il y a moins de 120 s), `last_command_mode`,
  `seconds_since_command`, `passive_expired` (fin du compte à rebours d'un mode passif), `soc`,
  `ongrid_power`. Une ligne de journal de niveau INFO signale chaque changement que Home Assistant
  n'a pas demandé (application Marstek, cloud, firmware).
- Limites selon le modèle (`device_capabilities.py`) : puissance maximale (`max_power_w` : Venus E
  et C 2 500 W, D 2 200 W, A 1 500 W, E mini 800 W) et nombre de créneaux manuels (10, E mini 6).
- Module `entity.py` : chaque entité déclare au coordinateur la catégorie de données qu'elle affiche.

### Modifié
- **Un seul chemin pour changer de mode** (`async_set_mode` du coordinateur de batterie), utilisé par
  les boutons et par les quatre services. Une seule commande `ES.SetMode` par action (l'API fait déjà
  3 essais de 12 s) ; plus de deuxième boucle d'essais dans les boutons (jusqu'à 2 min de blocage
  auparavant). Messages d'erreur distincts : batterie qui refuse, qui ne répond pas, injoignable.
- **Relevés programmés sur les lectures réussies** : une catégorie dont la lecture a échoué est
  relue au cycle suivant (avant : 10 min plus tard pour le compteur CT et le mode, 20 min pour le
  Wi-Fi). La lecture périodique du mode (`ES.GetMode`, toutes les ~10 min) n'est plus repoussée par
  les commandes : un contrôleur qui commande chaque minute ne masque plus un retour spontané en Auto.
- **Relecture du mode après une commande** seulement si le mode commandé diffère du dernier mode lu
  (moins de `ES.GetMode`, utile pour le firmware 148 signalé sensible à cette lecture).
- Wi-Fi et Bluetooth relevés seulement si une entité active les affiche, et dès le 2e cycle après
  le démarrage (avant : 20 min).
- Services `set_passive_mode`, `set_manual_schedule(s)` : refusent une puissance au-delà de la limite
  du modèle et un créneau inexistant ; `clear_manual_schedules` parcourt le nombre de créneaux du
  modèle ; plus de pauses de 0,3 / 0,5 s entre créneaux (l'espacement par batterie suffit).
  `services.yaml` : bornes à ±2 500 W, description précisant qu'écrire un créneau passe la batterie
  en mode Manuel.
- Entités : capteurs réseau et identité en catégorie diagnostic ; SSID, IP, passerelle, masque, DNS,
  modèle, MAC Bluetooth et Wi-Fi, adresse IP et « Bluetooth connected » désactivés par défaut
  (nouvelles installations). « Charging enabled » n'a plus la classe « en charge » (c'est une
  autorisation, pas un état).

### Corrigé
- **Cache d'une batterie écrasé** : une commande de mode reçue pendant un relevé était effacée par
  l'ancienne valeur à la fin du relevé (jusqu'à 10 min d'affichage faux). Le cache n'est plus jamais
  copié pendant une attente réseau ; une seule méthode l'écrit.
- Réponses UDP acceptées depuis n'importe quelle adresse : seules celles de la batterie visée sont
  prises en compte (adresse IP normalisée ; pas de filtre pour un nom d'hôte ni pour la découverte).
- Socket UDP perdu : rouvert à la commande suivante, un seul même si plusieurs commandes arrivent en
  même temps ; un client fermé au déchargement ne rouvre plus jamais de socket.
- Sauvegarde des compteurs d'énergie repoussée indéfiniment tant que des commandes arrivaient
  (risque de perte en cas d'arrêt brutal) : elle suit désormais les seuls cycles de relevé.
- Drapeau `skip_reload` resté levé quand la mise à jour de l'entrée ne changeait rien (le
  rechargement suivant aurait été ignoré).

### Retiré
- Capteurs « CT parse state » (champ absent de la documentation officielle, toujours inconnu) et
  « Discharge flag » (doublon du capteur binaire « Discharging enabled »).
- Code mort : boucle d'essais des boutons, constantes `MAX_RETRIES` / `RETRY_DELAY`, mises à jour de
  cache dupliquées entre boutons et services.

### À savoir pour la mise à jour
- Les entités existantes gardent leur état actif : désactiver à la main celles qui ne servent pas
  (sinon le Wi-Fi et le Bluetooth restent relevés).
- Supprimer les entités `*_ct_parse_state` et `*_discharge_flag` devenues orphelines.
- Un contrôleur externe qui envoyait plus de 2 500 W à une Venus E reçoit désormais une erreur.

## [Base de production] — 18-19/12/2026

État de départ de ce dépôt (commit `47998ed`), copie exacte de l'installation de référence.
Par rapport à jaapp 1.2.0.rc7, il comprend les modifications de mai 2026 (un socket UDP par batterie,
disjoncteur, délai entre commandes, options `poll_mode` / `poll_em`, étalement des relevés, édition
d'adresse IP) et celles des 18-19/12/2026 :
- `sanitize.py` : rejet des valeurs impossibles envoyées par le firmware (± (2³²−1) × 10ᵏ, puissances
  16 bits), compteurs d'énergie à croissance plausible, remise à zéro acceptée après 3 lectures
  cohérentes (batterie remplacée) ;
- totaux du système qui ne reculent jamais, conservés au redémarrage ;
- puissance batterie recalculée quand le firmware ne l'envoie pas ;
- fraîcheur des données mesurée sur la durée réelle du cycle ;
- délais : lectures 6 s × 2 essais, changement de mode 12 s × 3 essais ;
- nouvelle version de firmware enregistrée sans recharger l'intégration ;
- réparation Home Assistant quand une batterie répond avec une autre adresse MAC ;
- entités créées selon le modèle (pas de PV sur les Venus C et E, ni tension, courant, code erreur) ;
- publication sans repousser le relevé suivant.
