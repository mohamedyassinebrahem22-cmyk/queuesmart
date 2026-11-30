# queueusmart
Application web de file d’attente virtuelle pour services de proximité
Mohamed Yassine Brahem 
Projet de 1ère année, informatique appliquée
Statut : en cours, phase de conception
Documents de conception dans le dossier docs
# QueueSmart

Application web de file d'attente virtuelle pour services de proximité
(projet de 1ère année, informatique appliquée).

## Fonctionnalités
- Client : prendre un ticket via un QR code, suivre sa position avec un compte à rebours, annuler son ticket
- Commerçant : créer et ouvrir sa file, appeler le suivant, marquer servi ou absent, durée moyenne recalculée automatiquement, QR code, statistiques

## Technologies
Python, Flask, SQLite, HTML, CSS, JavaScript

## Installation
```
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```
Puis ouvrir http://127.0.0.1:5000

## Documentation
Le dossier `docs` contient le cahier des charges, les cas d'utilisation, le schéma de la base de données et les maquettes.

## Auteurs
[Mohamed Yassine Brahem] et [Ousama Msadak]
