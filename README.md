# Marstek Local API pour Home Assistant

Intégration `marstek_local_api` : lecture et pilotage des batteries Marstek Venus par leur API locale
(UDP, port 30000), sans passer par le cloud. Une ou plusieurs batteries par entrée.

Version modifiée de [jaapp/ha-marstek-local-api](https://github.com/jaapp/ha-marstek-local-api)
(1.2.0.rc7), dont elle garde le domaine, les entités et les services. Les changements sont décrits dans
[CHANGELOG.md](CHANGELOG.md).

> **Une seule des deux.** Les deux intégrations occupent le même dossier
> (`custom_components/marstek_local_api`) : installer ou mettre à jour l'une remplace l'autre.

## Ce qu'apporte cette version

- Une horloge et un canal par batterie : une batterie muette ne retarde pas les autres.
- Peu de requêtes : certaines batteries se taisent environ 40 s après `Bat.GetStatus`, lue au plus une
  fois par heure.
- Valeurs aberrantes écartées, compteurs d'énergie sans recul.
- Changements de mode non commandés signalés par l'événement `marstek_local_api_mode_changed`.
- « Remplacer une batterie » : entités, historique et automatisations conservés.

## Matériel

En service sur trois Venus E 3.0 (firmwares 148, 150 et 151). Les autres modèles prévus par le code
(Venus A, C, D) n'ont pas été essayés avec cette version.

## Installation

Il faut Home Assistant 2026.2 ou plus récent, et l'API locale activée dans l'application Marstek.
Réserver l'adresse IP de chaque batterie dans la box.

1. Dans le Marketplace (ex-HACS), ajouter `dbouchabou/marstek-local-api` comme dépôt personnalisé, de
   type « Intégration », puis le télécharger. Sans le Marketplace : copier
   `custom_components/marstek_local_api` dans le dossier `custom_components` de Home Assistant.
2. Redémarrer Home Assistant.
3. Ajouter l'intégration « Marstek Local API » : les batteries sont découvertes sur le réseau, ou
   ajoutées par leur adresse.

## Réglages

Dans les options : intervalle de relevé (15 à 900 s), délai entre deux requêtes, seuil de défaillance,
lectures du mode et du compteur, adresse, nom, ajout, retrait et remplacement d'une batterie.

## Services

| Service | Effet |
|---|---|
| `set_passive_mode` | Puissance fixe (négative en charge, positive en décharge) pendant une durée |
| `set_manual_schedule`, `set_manual_schedules` | Un ou plusieurs créneaux du mode manuel |
| `clear_manual_schedules` | Désactive tous les créneaux |
| `request_data_sync` | Relevé complet immédiat |

Les boutons « Auto », « AI » et « Manual » changent le mode d'une batterie.

## Développement

```
python -m pip install -r tests/requirements.txt
python -m pytest -q
```

Les PR visent `dev`. `master` ne reçoit que les versions publiées.
