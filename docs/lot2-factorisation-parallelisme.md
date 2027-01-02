# Lot 2 — factorisation et batteries indépendantes (spécification)

Base : branche `dev` après fusion du lot 1 (`b35b73b`), code qui tourne sur l'installation suivie depuis le 22/12/2026
(Home Assistant 2026.12.2, 3 × Venus E 3.0, firmwares 151 Bureau / 148 Salon / 150 Cellier, intervalle 120 s,
`request_delay` 5 s, `poll_mode` et `poll_em` actifs). Un contrôleur externe (S.I.M.B.A) appelle
`marstek_local_api.set_passive_mode` jusqu'à chaque minute et appuie sur les boutons « Auto mode ».
Numéros = liste `claude/marstek-local-api-ameliorations-2026-12-19.md`.

Règle de Damien (19/12) : **chaque batterie a sa propre horloge et son propre canal de communication ; les
règles de protection (délai entre deux requêtes, délais d'attente, réessais, disjoncteur) sont les mêmes pour
toutes et s'appliquent batterie par batterie ; on n'attend jamais une batterie pour s'occuper d'une autre.**
Préférence de Damien : code 100 % factorisé, logique partagée écrite une seule fois.

Contraintes communes
- `unique_id` des entités, identifiants des appareils et `entity_id` existants inchangés (historique conservé).
- Données de l'entrée de configuration inchangées (pas de migration de `entry.data`) ; options inchangées.
- Compatible Home Assistant 2026.2 → 2026.12, Python 3.13.
- Tout le comportement du lot 1 est conservé (cache à écrivain unique, chemin unique de changement de mode,
  relecture conditionnelle, événement `marstek_local_api_mode_changed`, filtre UDP, limites par modèle,
  sanitizer, totaux qui ne reculent jamais, `_KeepPollSchedule` ou équivalent).
- Les tests existants restent verts (adaptés sans les affaiblir) ; chaque fonction ci-dessous a ses tests.
- Une fonction = un ou plusieurs commits dédiés (messages en français, style Gitmoji), dans l'ordre E, A, B, C, D.

---

## Fonction E — factorisation (n° 29, et n° 31 en partie)
Objectif : un seul chemin de code, « une batterie » = cas particulier « liste d'une batterie ».
- `__init__.py` : un seul chemin d'installation. Une entrée à une batterie (`entry.data` avec `host`) est
  convertie en mémoire en liste d'un appareil (même clé `ble_mac`/`wifi_mac`, même nom, même firmware) ;
  l'entrée multi-batteries garde sa liste. Un seul type de coordinateur système, qu'il y ait une ou plusieurs
  batteries. Les entités système (agrégats « Marstek System ») ne sont créées que pour une entrée
  multi-batteries (clé `devices`), quel que soit le nombre de batteries de sa liste — y compris une
  liste réduite à une batterie (comportement actuel, figé par `tests/test_identities.py`) ; jamais pour
  une entrée à une batterie (`host` au premier niveau).
- Plates-formes `sensor`, `binary_sensor`, `button` : une seule classe d'entité de batterie par plate-forme
  (plus de doublon « single » / « multi-device »), dérivée d'une base commune dans `entity.py` qui porte :
  le `DeviceInfo` (construit à un seul endroit), `has_entity_name`, l'`unique_id` `{mac}_{key}`, la déclaration
  de catégorie (lot 1), la disponibilité (fonction D). Une base commune pour les entités système.
  Chaque entité de batterie s'abonne au coordinateur de SA batterie (plus au coordinateur système), pour
  qu'un relevé d'une batterie ne rafraîchisse que ses entités.
- Les `DeviceInfo` gardent exactement les identifiants actuels : `(DOMAIN, mac)` pour une batterie,
  `(DOMAIN, f"system_{...}")` pour le système avec la même valeur qu'aujourd'hui.
- Services : un seul résolveur appareil → coordinateur de batterie (le système refusé avec un message clair).
- Diagnostics : une seule fonction d'instantané par batterie ; ajouter l'état du disjoncteur, les dernières
  lectures par catégorie, la cadence mesurée ; masquer aussi `wifi_mac`, `ble_mac`, `ip`, `sta_ip`,
  `sta_gate`, `sta_dns`, `wifi_name`, `ssid`.
- Modernisation : `entry.runtime_data` au lieu de `hass.data[DOMAIN][entry_id]` (garder un registre interne
  pour que les services retrouvent les entrées chargées) ; descriptions d'entités `@dataclass(frozen=True,
  kw_only=True)` ; `config_entry` passé à `DataUpdateCoordinator` ; import `DhcpServiceInfo` depuis
  `homeassistant.helpers.service_info.dhcp`.
- Constantes : utiliser les constantes d'état (`BATTERY_STATE_*`) au lieu des littéraux « charging »,
  « discharging », « idle » ; supprimer les constantes et imports inutilisés (pyflakes propre sur tout le
  paquet).

## Fonction A — horloge et canal par batterie (n° 36, n° 3)
- Chaque coordinateur de batterie a sa propre horloge à **cadence fixe** : un relevé toutes les
  `scan_interval` secondes mesurées de début à début (pas « 120 s après la fin du relevé »). Si le relevé
  précédent n'est pas fini à l'échéance, cette échéance est sautée (journal DEBUG), jamais empilée.
- Plus de relevé commun : le coordinateur système ne relève rien. Il recalcule les agrégats et publie à
  chaque publication d'une batterie (relevé, changement de mode, relecture), avec les dernières valeurs
  fraîches des autres batteries.
- Suppression du départ décalé (`_compute_stagger_step`, `STAGGER_*`) : chaque horloge démarre
  immédiatement à l'installation.
- Démarrage : l'installation de l'entrée n'attend aucune batterie. Les entités sont créées tout de suite ;
  chaque batterie fait son premier relevé en tâche de fond ; une batterie muette reste indisponible et
  continue d'être relevée (avec le disjoncteur). Le modèle et le firmware viennent de `entry.data` jusqu'au
  premier `Marstek.GetDevice` (comme aujourd'hui).
- Abandon rapide (n° 3) : si `ES.GetStatus` échoue (après ses essais), le reste du relevé de cette batterie
  est abandonné pour ce cycle (les autres batteries ne sont pas concernées).
- `request_data_sync` : déclenche immédiatement un relevé complet de chaque batterie visée, chacune de son
  côté, sans attendre les autres ; ne décale pas l'horloge à cadence fixe.
- Sauvegarde des compteurs : au plus une écriture par minute, jamais repoussée indéfiniment (ne pas
  relancer `async_delay_save` s'il y a déjà une sauvegarde en attente). Avec trois batteries qui publient
  à tour de rôle, la sauvegarde doit avoir lieu.
- Mesure de la cadence réelle par batterie (diagnostic) et fraîcheur calculée sur la période de chaque
  batterie.
- Le délai `request_delay` entre deux commandes, les essais et le disjoncteur restent par batterie
  (déjà dans `MarstekUDPClient`).

## Fonction B — réémission rapide dans une même fenêtre d'attente (n° 4)
Constat : tous les essais d'une commande portent le même identifiant de message ; une trame perdue coûte
aujourd'hui 6 s + pause + 2ᵉ envoi (≈ 8 s), et jusqu'à ~40 s pour un changement de mode.
- Dans une fenêtre d'attente, réémettre la même trame (même identifiant) toutes les `RESEND_INTERVAL`
  secondes (2 s) tant qu'aucune réponse n'est arrivée ; la première réponse reçue termine la commande ;
  les réponses en double sont ignorées.
- Lectures : une seule fenêtre de 6 s (envois à 0, 2, 4 s). Changement de mode : fenêtres de 12 s,
  2 essais (envois toutes les 2 s dans chaque fenêtre, pause de backoff entre les deux fenêtres).
  Quand le disjoncteur de la batterie est ouvert ou semi-ouvert, un changement de mode se fait en une
  seule fenêtre de 12 s avec un envoi toutes les 4 s (`RESEND_INTERVAL_DEGRADED`), erreur « pas de
  réponse » si rien ne répond (décision du 22/12, relecture de B).
- `request_delay` s'applique entre deux commandes différentes, pas entre les réémissions d'une même
  commande. Une batterie ne reçoit jamais plus d'une trame toutes les 2 s.
- Statistiques : compter les réémissions et la latence depuis le premier envoi ; diagnostic.
- Le premier relevé (court, 1 essai) garde un délai court (5 s) avec la même réémission.

## Fonction C — mode lu à chaque cycle (n° 2)
- `ES.GetMode` lu à chaque relevé pour les batteries dont le firmware est ≥ `MODE_EVERY_CYCLE_MIN_FIRMWARE`
  (150) ; en dessous (Salon, 148, firmware signalé sensible à cette lecture), lecture inchangée (palier
  moyen, ~10 min). L'option `poll_mode` désactive toujours la lecture du mode.
  Le firmware pris en compte est le dernier connu : après un retour 151 → 148, le mode reste lu à chaque
  relevé jusqu'à la lecture suivante de `Marstek.GetDevice` (palier lent, ≤ 20 min).
- `Bat.GetStatus` reste lu à chaque relevé (variante « +1 commande » de la liste).
- La relecture conditionnelle après une commande (lot 1) reste ; quand le mode est lu à chaque cycle, la
  relecture n'a lieu que si le prochain relevé est à plus de 20 s.
- L'événement de changement de mode et la trace « non commandé » profitent de la lecture plus fréquente
  (retour spontané en Auto vu en ≤ 2 min au lieu de ≤ 10 min).

## Fonction D — disponibilité (n° 11)
- Batterie « joignable » : dernière réponse réussie de cette batterie il y a moins de
  `STALENESS_MISSED_POLLS + 0,5` périodes de relevé (sa cadence mesurée). Nouveau capteur binaire de
  connectivité par batterie (catégorie diagnostic, `unique_id` `{mac}_reachable`, nom « Reachable »),
  attribut : état du disjoncteur (les secondes depuis la dernière réponse sont le capteur « Last message
  received » : en attribut, elles écriraient un état à chaque publication). Valeur inconnue au démarrage
  tant que la batterie n'a pas répondu ni dépassé le seuil.
- Toutes les entités de batterie (capteurs, capteurs binaires ; les boutons restent disponibles, voir
  plus bas) passent indisponibles quand la batterie n'est pas joignable (au lieu de garder indéfiniment la dernière valeur) ; les capteurs binaires
  appliquent aussi la fraîcheur de leur catégorie (valeur inconnue si périmée), comme les capteurs.
- Exceptions : les capteurs de compteurs d'énergie (`total_increasing`) restent disponibles avec leur
  dernière valeur valide tant que la batterie a répondu au moins une fois depuis le démarrage (évite des
  trous dans les statistiques d'énergie) ; « Last message received » reste disponible.
  Les boutons de mode restent aussi disponibles (décision du 22/12) : Home Assistant ignore sans erreur
  un appui sur une entité indisponible, or S.I.M.B.A appuie sur « Auto mode » ; comme les services, ils
  essaient (fenêtre dégradée de B) et remontent « did not answer ».
- Entités système : disponibles s'il y a au moins une batterie joignable ; les sommes ne prennent que les
  batteries fraîches (comportement actuel). Leurs compteurs d'énergie suivent la même exception que
  ceux des batteries (dernière valeur gardée), avec la règle de démarrage des totaux (inconnus tant que
  chaque batterie n'a pas répondu, ou 30 min).

---

## Tests attendus (pytest, Home Assistant réel 2026.2.3)
- E : installation d'une entrée à une batterie et d'une entrée à trois batteries ; mêmes `unique_id` et
  identifiants d'appareil qu'avant (comparer à une liste figée tirée du code actuel) ; pas d'entités système
  à une batterie ; diagnostics masqués.
- A : trois batteries à latences différentes → chacune publie dès sa réponse, une batterie lente ou muette
  ne retarde pas les autres ; cadence fixe de début à début, échéance sautée si relevé en cours ;
  installation qui ne bloque pas sur une batterie muette ; abandon du cycle sur échec d'ES ;
  `request_data_sync` indépendant ; sauvegarde des compteurs effective malgré des publications continues.
- B : réémissions à 2 s puis 4 s avec le même identifiant, réponse au 2ᵉ envoi acceptée, doublon ignoré,
  pas de réémission après réponse, `request_delay` respecté entre deux commandes distinctes, statistiques.
- C : mode lu à chaque cycle en firmware 151, au palier moyen en 148, jamais si `poll_mode` est faux ;
  retour spontané en Auto signalé au cycle suivant.
- D : batterie muette → entités indisponibles après le délai, compteurs d'énergie restent disponibles,
  capteur « Reachable » ; capteurs binaires inconnus quand leur catégorie est périmée ; retour à la normale
  à la première réponse.
