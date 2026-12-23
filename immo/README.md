# Recherche de location

Python 3 seul (bibliothèque standard), aucune dépendance.

    cp config.example.json config.json   # puis renseigner ville, budget, date d'arrivée
    python3 immo.py collect              # toutes les sources
    python3 immo.py report               # data/classement.md, .csv, .json

Sources collectées automatiquement : Bien'ici, LocService, ParuVendu, Figaro Immobilier,
Laforêt, Orpi, ImmoJeune.

## Leboncoin et SeLoger

Ces sites refusent les clients automatisés ; l'outil ne contourne pas leur protection.
Depuis votre navigateur, enregistrez une page de résultats Leboncoin ou une fiche SeLoger
(Ctrl+S, « Page web, HTML seul »), déposez-la dans `import/`, puis :

    python3 immo.py collect importation && python3 immo.py report

L'arrêt de tram et la distance à la place d'Armes viennent des coordonnées IGN écrites dans `immo.py`.
