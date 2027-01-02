# Lot 1 — corrections sûres (spécification)

Base : `custom_components/marstek_local_api/` = copie exacte de ce qui tourne sur l'installation suivie le 22/12/2026
(Home Assistant 2026.12.2, 3 × Venus E 3.0, firmwares 151 / 148 / 150, intervalle 120 s, `request_delay` 5 s).
Numéros = liste `claude/marstek-local-api-ameliorations-2026-12-19.md`.

Règles générales
- Aucun changement de comportement hors de ce qui est listé. Pas de factorisation globale (c'est le lot 2),
  mais toute logique ajoutée ou touchée ici est écrite UNE seule fois (pas de copier-coller entre les variantes
  « une batterie » et « plusieurs batteries », ni entre boutons et services).
- Les identifiants uniques (`unique_id`) des entités existantes ne changent pas.
- Compatible Home Assistant 2026.2 → 2026.12, Python 3.13.
- Chaque point a au moins un test (dossier `tests/`).

## 1. Cache d'une batterie jamais écrasé (n° 1)
Problème : `MarstekDataUpdateCoordinator._async_update_data` copie `self.data` au début et le repose à la fin
(5 à 30 s plus tard) ; `async_poll_mode`, les services (`_apply_local_mode_state`) et les boutons
(`_update_cached_mode`) écrivent le même cache entre-temps → une commande de mode reçue pendant un relevé
est écrasée par l'ancienne valeur.
Correction :
- Une seule méthode du coordinateur de batterie écrit une catégorie dans le cache :
  `_store_category(category, payload)` → met à jour `self.data[category]` (crée `self.data` si `None`) et
  `category_last_updated[category]` immédiatement, de façon synchrone. Aucune copie de `self.data` n'est gardée
  pendant une attente réseau, nulle part.
- `_async_update_data` écrit chaque catégorie dès sa réception via cette méthode et renvoie `self.data`
  à la fin (avec `_diagnostic`).
- `async_poll_mode` passe par la même méthode, puis publie.
- Les services et les boutons n'écrivent plus le cache eux-mêmes : voir point 2.

## 2. Un seul chemin pour changer de mode (n° 5 + centralisation)
- Nouvelle méthode du coordinateur de batterie : `async_set_mode(config: dict) -> None`
  1. `await self.api.set_es_mode(config)` (l'API fait déjà ses essais — 3 × 12 s au lot 1, 2 fenêtres de 12 s avec réémission toutes les 2 s depuis le lot 2 ; ne rien réessayer au-dessus) ;
  2. si la batterie refuse (`False`) → `HomeAssistantError` « refus » ; si elle ne répond pas
     (`MarstekAPIError`) → `HomeAssistantError` « pas de réponse » (messages distincts) ;
  3. si accepté : enregistre la commande (point 7), écrit l'état local du mode via `_store_category("mode", …)`
     en fusionnant avec le mode courant (même logique qu'aujourd'hui dans `_mode_state_from_config` /
     `_apply_local_mode_state`), publie (point 3), puis programme la relecture `async_poll_mode`
     en tâche de fond (`hass.async_create_task`), sans l'attendre — sauf si le dernier mode LU est déjà le
     mode commandé (la relecture ne pourrait que le confirmer ; ES.GetMode reste rare pour le firmware 148).
- Boutons (les 2 classes) et services (`set_manual_schedule`, `set_manual_schedules`, `clear_manual_schedules`,
  `set_passive_mode`) appellent tous `async_set_mode`. Supprimer la boucle `MAX_RETRIES` des boutons
  (et la constante si elle n'est plus utilisée), `_update_cached_mode`, `_update_device_cache`,
  `_apply_local_mode_state`, `_refresh_after_write` s'ils deviennent inutiles.
- Les services multi-créneaux gardent leur boucle sur les créneaux, mais chaque créneau passe par
  `async_set_mode` (sans la relecture à chaque créneau : prévoir un paramètre `read_back: bool = True`).
  Supprimer leurs `asyncio.sleep(0.5)` / `0.3` : l'API espace déjà les commandes (`request_delay`).

## 3. Publication depuis le coordinateur de batterie
- Le coordinateur multi-batteries enregistre auprès de chaque coordinateur de batterie un rappel de publication
  (`device_coordinator.set_publisher(callable)`), qui appelle son `async_publish()`.
- `MarstekDataUpdateCoordinator._publish()` : appelle ce rappel s'il existe, sinon
  `self.async_set_updated_data(self.data)` (mode une batterie). `_KeepPollSchedule` reste en place.

## 4. Relevés : catégorie due seulement si elle n'a pas été lue récemment (n° 6)
Problème : `tier_last_polled[...] = now` est posé même si la lecture a échoué → CT et mode attendent 10 min
de plus, Wi-Fi 20 min.
Correction : supprimer `tier_last_polled`. Une catégorie est due si sa dernière lecture RÉUSSIE
(`category_last_read`, mis à jour par les seules lectures ; l'état local écrit après une commande ne
compte pas, sinon une commande par minute repousserait indéfiniment ES.GetMode) date de plus que la période nominale de son palier moins une demi-période de base
(même seuil qu'aujourd'hui dans `_tier_due`), ou si elle n'a jamais été lue, ou après `force_full_poll()`
(drapeau remis à faux à la fin du relevé suivant). `es` et `battery` restent lus à chaque cycle.
Catégories : es/battery = rapide ; em/pv/mode = moyen ; device/wifi/ble = lent.
Premier relevé : `device` lu en premier (inchangé) ; wifi et ble lus dès le premier relevé s'ils sont utilisés
(point 5) — il n'y a plus l'attente de 20 min.

## 5. Ne relever que ce qui sert (n° 24, partie relevé)
- Chaque entité capteur / capteur binaire de batterie qui dépend d'une catégorie la déclare au coordinateur
  dans `async_added_to_hass` (`device_coordinator.register_category_use(category)`) et la retire dans
  `async_will_remove_from_hass`. Les entités désactivées ne sont pas ajoutées, donc ne déclarent rien.
  Ajouter le champ `category` aux descriptions de capteurs binaires (battery / ble / em).
- `wifi` et `ble` ne sont relevés que si au moins une entité les déclare. `device`, `es`, `battery`, `mode`
  sont toujours relevés ; `em` suit l'option `poll_em` comme aujourd'hui ; `pv` reste réservé aux modèles PV.

## 6. Entités (n° 23, 24, 25)
- Supprimer les descriptions : `ct_parse_state` (champ `parse_state` absent de la doc officielle, toujours
  inconnu) et `battery_discharge_flag` (doublon du capteur binaire « Discharging enabled »).
- Catégorie diagnostic (`EntityCategory.DIAGNOSTIC`) pour : wifi_rssi, wifi_ssid, wifi_ip, wifi_gateway,
  wifi_subnet, wifi_dns, device_model, firmware_version, ble_mac, wifi_mac, device_ip, last_message_received,
  et le capteur binaire bluetooth_connected.
- Désactivées par défaut (`entity_registry_enabled_default=False`) parmi elles : wifi_ssid, wifi_ip,
  wifi_gateway, wifi_subnet, wifi_dns, device_model, ble_mac, wifi_mac, device_ip, bluetooth_connected.
  Restent actives : wifi_rssi, firmware_version, last_message_received.
- Capteur binaire « Charging enabled » : retirer `device_class=BATTERY_CHARGING` (c'est une autorisation,
  pas un état de charge).

## 7. Trace des changements de mode non commandés (n° 22)
- `async_set_mode` mémorise la dernière commande acceptée : mode, heure (monotonic + horodatage), et pour le
  passif `power` et `cd_time`.
- Quand une lecture de mode (relevé ou relecture) donne un mode différent du mode connu précédemment,
  émettre l'événement Home Assistant `marstek_local_api_mode_changed` avec :
  `device_mac`, `host`, `from_mode`, `to_mode`, `commanded` (bool : le nouveau mode est celui de la dernière
  commande et elle date de moins de 120 s), `last_command_mode`, `seconds_since_command`,
  `passive_expired` (bool : dernière commande = Passive et `seconds_since_command >= cd_time`),
  `soc` (dernier `bat_soc`/`soc` connu), `ongrid_power` (dernière valeur connue).
- Si `commanded` est faux et `passive_expired` est faux : ligne de journal niveau INFO
  « Mode change not commanded by Home Assistant: <mac> <from> -> <to> (… s after last command <mode>) ».
- Pas d'événement au premier mode lu après le démarrage (pas de mode précédent connu).

## 8. Réponses UDP : contrôle de l'expéditeur et socket fermé (n° 7a, 7c)
- `MarstekUDPClient._handle_message` : si `self.host` est défini et `addr[0] != self.host`, ignorer le
  datagramme (journal DEBUG). La découverte (host `None`) n'est pas filtrée.
- `MarstekProtocol.connection_lost(exc)` : marque le client déconnecté (`_connected = False`,
  `transport = None`, `protocol = None`) pour que la commande suivante rouvre un socket (`send_command`
  appelle déjà `connect()` si non connecté). Journal WARNING si `exc` n'est pas `None`.

## 9. Services bornés selon le modèle (n° 32)
- `device_capabilities.py` : ajouter `max_power_w` (VenusA 1500, VenusD 2200, VenusC 2500, VenusE 2500,
  « VenusE mini » 800, défaut 2500) et utiliser `schedule_slots` (VenusE mini : 6, autres 10).
- `set_passive_mode` / `set_manual_schedule(s)` : refuser (`HomeAssistantError` clair) une puissance dont la
  valeur absolue dépasse `max_power_w` du modèle de la batterie visée, et un `time_num` ≥ `schedule_slots`.
  Le schéma voluptuous peut rester large ; le contrôle se fait dans le gestionnaire, une seule fonction de
  validation partagée.
- `clear_manual_schedules` : boucle sur `schedule_slot_count(modèle)` au lieu de `MAX_SCHEDULE_SLOTS`.
- `services.yaml` : bornes des sélecteurs de puissance à ±2500, descriptions mises à jour (dire que tout
  créneau écrit passe la batterie en mode Manuel).

## 10. Drapeau `skip_reload` (n° 13c)
Dans `_update_device_version`, si `async_update_entry` renvoie `False` (rien n'a changé), retirer
`skip_reload` aussitôt.

## Tests (pytest)
Les tests utilisent le paquet `homeassistant` réel installé (2026.2.3) quand c'est possible, sinon des
doublures simples. Couvrir au minimum :
- relevé en cours + commande de mode pendant l'attente réseau → le mode commandé n'est pas écrasé ;
- `async_poll_mode` ne repose pas de mesures anciennes ;
- bouton et service appellent `set_es_mode` une seule fois ; refus et absence de réponse donnent deux messages
  différents ;
- catégorie en échec relue au cycle suivant ; `force_full_poll` ;
- wifi/ble non relevés sans entité qui les utilise ;
- événement de changement de mode : commandé, non commandé, fin de passif, pas d'événement au premier relevé ;
- datagramme d'une autre adresse ignoré ; `connection_lost` puis commande → reconnexion ;
- puissance et créneau hors limites refusés pour VenusE ;
- les tests existants (`tests/test_sanitize.py`, `tests/test_coordinator.py`) passent toujours (à adapter
  aux nouvelles API si nécessaire, sans affaiblir ce qu'ils vérifient).
