# Lot 3 — charge réduite et anomalies restantes

## Constat (mesures sur l'installation suivie, 22 au 26/12/2026)
- Bureau (firmware 151) : 170 silences sur 192 commencent 5 à 25 s après le début d'un relevé. 77 retours non commandés en Auto sur 98 suivent un silence.
- `ES.GetStatus` et `Bat.GetStatus` répondent toujours (0 échec sur 325) ; la requête envoyée après `Bat.GetStatus` échoue (`ES.GetMode` 32/340, `EM.GetStatus` 14/77). La batterie se bloque environ 40 s juste après `Bat.GetStatus`, ou à la deuxième requête d'une rafale : les mesures ne départagent pas les deux.
- 26/12 : une batterie commandée en Passif −2 500 W déchargeait à 2 490 W pendant que « Operating mode » affichait encore Passif (mode lu toutes les 10 min en firmware 148).

## Invariants (ne rien casser)
- Services, paramètres, `unique_id`, `entity_id`, noms, événement `marstek_local_api_mode_changed`, options et données d'entrée existantes inchangés. S.I.M.B.A utilise `set_passive_mode`, `button.press`, et lit état de charge, puissance au réseau, puissance sortie, mode, capacités, température, autorisations.
- Une horloge et un canal par batterie ; aucune batterie n'en attend une autre.
- Un seul chemin de code par fonction (factorisation), pas de code mort laissé derrière.
- Compatible Home Assistant 2026.2 et 2026.12.

## C1. Une requête à la fois
- À chaque échéance de l'horloge : `ES.GetStatus` seul.
- À mi-intervalle (`scan_interval / 2` plus tard) : au plus **une** autre lecture, parmi les catégories dues (battery, em, pv, mode, device, wifi, ble), celle dont la dernière **tentative** est la plus ancienne (jamais tentée d'abord ; à égalité, l'ordre de cette liste). Trier sur la tentative et non sur la réussite : une catégorie qui échoue toujours ne doit pas affamer les autres.
- Pas de lecture à mi-intervalle si l'`ES.GetStatus` du cycle n'a pas eu de réponse, si le disjoncteur est ouvert, si un relevé est en cours, ou si l'entrée est déchargée. Le minuteur est annulé au déchargement.
- Exceptions en rafale, comme aujourd'hui : premier relevé après le chargement, et relevé demandé (`request_data_sync`, `update_entity` garde son comportement actuel s'il est plus simple de le traiter comme une demande complète).
- Les périodes restent calculées sur la dernière lecture réussie (`category_last_read`).

## C2. `Bat.GetStatus` tous les 5 relevés
> Remplacé par la version 1.3.1 (une fois par heure) : voir `CHANGELOG.md`.
- « battery » passe au palier moyen. Exception : si `ES.GetStatus` ne fournit pas `bat_soc`, « battery » reste à chaque relevé (l'état de charge n'a pas d'autre source).
- Palier lent (device, wifi, ble) : 30 relevés au lieu de 10.
- Période minimale : 10 min (palier moyen) et 1 h (palier lent). Un intervalle court n'accélère que `ES.GetStatus` (puissances, état de charge, énergie).

## C3. État de charge pris dans `ES.GetStatus`
- Une seule fonction donne l'état de charge d'une batterie : `es.bat_soc` si « es » est frais et le contient, sinon inconnu ; `battery.soc` ne sert que si `ES.GetStatus` ne donne pas l'état de charge (une source lue moins souvent serait encore plus ancienne). Utilisée par « State of charge », « Available capacity », les agrégats (moyenne, capacité disponible) et l'événement de changement de mode.
- La capacité nominale étant fixe, prendre sa dernière valeur valide (`sanitizer.last_valid`), comme le fait déjà le total.

## C4. Abandon au premier silence
- Dans un relevé en rafale, dès qu'une lecture reste sans réponse, le reste du relevé est abandonné (aujourd'hui : seulement pour `ES.GetStatus`). Une réponse en erreur (JSON-RPC) n'est pas un silence : on continue.

## C5. Mode : relu quand la puissance contredit la commande
- Retirer la lecture du mode à chaque relevé (`MODE_EVERY_CYCLE_MIN_FIRMWARE`, `mode_every_cycle`, `MODE_READ_BACK_MIN_DELAY`) : le mode revient au palier moyen pour tous les firmwares.
- Après chaque `ES.GetStatus` réussi, si la dernière commande acceptée est Passif et date de plus de 30 s, comparer `ongrid_power` (positif en décharge) à la puissance commandée P (même signe) :
  - P = 0 : contradiction si |ongrid_power| > 50 W ;
  - P ≠ 0 : contradiction si la puissance dans le sens commandé est inférieure à 50 W (ou à la moitié de |P| si |P| < 100 W) : arrêt ; ou sens inverse au-delà de 50 W.
- Le passif arrivé à échéance (`cd_time`) compte aussi comme une contradiction tant que le mode n'a pas été relu depuis.
- Un arrêt qui dure (batterie pleine commandée en charge) ne provoque qu'une lecture du mode, puis le palier moyen. Les autres contradictions (sens inverse, puissance alors que 0 W est commandé) le font relire à chaque relevé tant qu'il est lu Passif ; la lecture à mi-intervalle n'est sautée que la première fois.
- En cas de contradiction, `ES.GetMode` est lu tout de suite dans ce relevé (si l'option `poll_mode` est active), et la lecture à mi-intervalle de ce cycle est sautée. Constantes nommées.
- Après une commande acceptée, la relecture du mode est conservée telle quelle, sans la règle des 20 s.

## C6. Client UDP
- Une réponse en erreur JSON-RPC prouve que la batterie répond : elle ferme le disjoncteur au lieu de compter comme un échec.
- Trame illisible (UTF-8 invalide, `error` ou `result` d'un type inattendu) : ignorée ou traitée comme une erreur, sans exception perdue dans une tâche.

## C7. Une batterie n'est jamais perdue au démarrage
- Si l'ouverture du socket d'une batterie échoue, elle garde son coordinateur et ses entités ; le socket est rouvert à la commande suivante (`send_command` le fait déjà).
- `system_unique_id` se calcule sur les batteries configurées, pas sur celles dont le socket s'est ouvert.
- Conséquence : `ConfigEntryNotReady` ne sert plus que si aucun socket ne s'ouvre.

## C8. Valeurs inconnues au lieu de fausses
- « Power in » et « Power out » : inconnu si la puissance est inconnue (aujourd'hui 0).
- « Charging enabled » et « Discharging enabled » : inconnu si le champ manque (aujourd'hui « off »).

## C9. Renommage d'une batterie
- Le nom saisi va dans un champ `name` de la batterie ; `device` reste le modèle. `device_name` utilise `name` s'il existe. Le modèle annoncé par la batterie n'efface plus le nom.

## C10. Divers
- Horloge système reculée : un âge négatif rend la catégorie due (sinon plus aucune lecture jusqu'au rattrapage).
- `async_remove_entry` supprime le fichier `.storage` des compteurs ; `async_remove_config_entry_device` autorise la suppression d'un appareil qui n'est plus une batterie configurée ni le système.
- Textes des options (en, fr) mis à jour si le palier décrit change.

## C11. Corrections de la relecture indépendante (27/12)
- Un même ordre répété garde la date du premier pour le contrôle de la puissance (C5) : répété chaque minute, il masquait la contradiction.
- Une lecture du mode sans succès ne fait sauter qu'une lecture à mi-intervalle.
- Ordre abandonné 27 s après l'appel, attente d'une lecture comprise : jamais appliqué après les 30 s d'un client HTTP.
- Une seule relecture du mode en attente : une batterie qui se réveille et répond à dix ordres d'un coup n'en provoque plus dix, qui bloquaient l'ordre suivant.
- Compteur accepté un peu plus bas (moins de 10 %) : nouvelle base, rien d'ajouté au total du système (avant : toute sa valeur).
- Batterie injoignable exclue des moyennes et capacités du système.
- Mode inconnu (redémarrage, panne) relu en premier, une fois par période.
- Fichier des compteurs illisible : jamais réécrit vide.
- Sonde du disjoncteur 45 s après un échec, plus repoussée par des ordres sans réponse.
- Horloge reculée : une valeur datée du futur n'est plus « fraîche ».

## Tests attendus
Un test par point, plus : simulation de 24 h d'une batterie (nombre de requêtes par type, jamais deux lectures à moins de 5 s hors exceptions, chaque catégorie fraîche en permanence) ; firmware 148, 150 et 151 identiques ; une catégorie toujours en échec n'affame pas les autres ; les tests existants adaptés seulement quand le comportement voulu change, jamais affaiblis.

## Hors périmètre
Profondeur de décharge, mode UPS, remplacement d'une batterie avec reprise d'historique, réaffirmation automatique du mode (rôle de S.I.M.B.A).
