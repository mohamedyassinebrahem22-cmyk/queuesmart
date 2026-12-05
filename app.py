import calendar
import io
import os
import sqlite3
import time
from functools import wraps

import segno
from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, jsonify, send_file, Response)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
# En ligne, la clé vient du fichier WSGI (variable SECRET_KEY) ; en local, valeur par défaut.
app.secret_key = os.environ.get("SECRET_KEY", "cle-de-developpement-locale")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, "queuesmart.db")
SCHEMA = os.path.join(BASE_DIR, "database", "schema.sql")

LIBELLES = {
    "en_attente": "En attente",
    "appele": "Appelé",
    "servi": "Servi",
    "absent": "Absent",
    "annule": "Annulé",
}


# ---------- Base de données ----------

def get_db():
    connexion = sqlite3.connect(DATABASE)
    connexion.row_factory = sqlite3.Row
    connexion.execute("PRAGMA foreign_keys = ON")
    return connexion


def init_db():
    connexion = get_db()
    with open(SCHEMA, encoding="utf-8") as f:
        connexion.executescript(f.read())
    connexion.close()


def base_prete():
    """Vrai si les tables existent déjà dans la base."""
    db = get_db()
    existe = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='Commerce'"
    ).fetchone()
    db.close()
    return existe is not None


if not base_prete():
    init_db()


# ---------- Outils ----------

def connexion_requise(fonction):
    """Réserve une page aux commerçants connectés."""
    @wraps(fonction)
    def verifier(*args, **kwargs):
        if "commerce_id" in session:
            db = get_db()
            existe = db.execute(
                "SELECT 1 FROM Commerce WHERE id = ?", (session["commerce_id"],)
            ).fetchone()
            db.close()
            if existe:
                return fonction(*args, **kwargs)
            session.clear()
        flash("Veuillez vous connecter.")
        return redirect(url_for("connexion"))
    return verifier


def get_file(commerce_id):
    """Retourne la file du commerce, ou None s'il n'en a pas."""
    db = get_db()
    ma_file = db.execute(
        "SELECT * FROM File WHERE id_commerce = ?", (commerce_id,)
    ).fetchone()
    db.close()
    return ma_file


def formater_duree(secondes):
    """Transforme des secondes en texte HH:MM:SS."""
    heures, reste = divmod(int(secondes), 3600)
    minutes, secondes = divmod(reste, 60)
    return f"{heures:02d}:{minutes:02d}:{secondes:02d}"


def en_secondes(texte):
    """Transforme une date de la base (UTC, 'AAAA-MM-JJ HH:MM:SS') en secondes."""
    return calendar.timegm(time.strptime(texte, "%Y-%m-%d %H:%M:%S"))


def duree_moyenne(db, file_id, duree_depart):
    """Durée moyenne d'un service, en secondes.

    Moyenne des 5 derniers tickets servis. Sans historique, on utilise
    la durée de départ (en minutes) donnée à la création de la file.
    Retourne (secondes, est_calculee_sur_des_services_reels).
    """
    lignes = db.execute(
        "SELECT CAST(ROUND((julianday(heure_fin) - julianday(heure_appel)) * 86400) AS INTEGER) AS duree "
        "FROM Ticket "
        "WHERE id_file = ? AND statut = 'servi' "
        "AND heure_appel IS NOT NULL AND heure_fin IS NOT NULL "
        "ORDER BY heure_fin DESC, id DESC LIMIT 5",
        (file_id,),
    ).fetchall()
    if not lignes:
        return duree_depart * 60, False
    return int(sum(l["duree"] for l in lignes) / len(lignes)), True


def ticket_en_cours(db, file_id):
    """Ticket actuellement appelé (service en cours), ou None."""
    return db.execute(
        "SELECT *, CAST((julianday('now') - julianday(heure_appel)) * 86400 AS INTEGER) AS ecoule "
        "FROM Ticket WHERE id_file = ? AND statut = 'appele'",
        (file_id,),
    ).fetchone()


def estimer(db, file_id, numero_limite, cree, moyenne):
    """Estime l'attente avant un ticket (ou avant un nouvel arrivant).

    Principe : l'estimation est une HEURE PRÉVUE (une cible). Elle ne change
    que lorsqu'un événement se produit (appel, fin de service, annulation,
    nouvelle durée moyenne). Entre deux événements, le temps restant ne fait
    que diminuer : il ne remonte donc jamais tout seul.

    - un service en cours finit à : heure d'appel + durée moyenne ;
    - chaque client en attente devant ajoute une durée moyenne ;
    - si personne n'est servi, on part du dernier événement (arrivée du
      ticket ou fin du dernier service devant lui).

    Retourne (personnes_devant, secondes_restantes, estimation_figee).
    L'estimation est « figée » quand le service en cours dépasse la durée
    moyenne : on ne sait pas quand il se termine.
    """
    maintenant = time.time()
    devant_lignes = db.execute(
        "SELECT statut, heure_appel FROM Ticket "
        "WHERE id_file = ? AND numero < ? AND statut IN ('en_attente', 'appele')",
        (file_id, numero_limite),
    ).fetchall()
    devant = len(devant_lignes)
    if devant == 0:
        return 0, 0, False

    en_service = [l for l in devant_lignes if l["statut"] == "appele"]
    en_attente = devant - len(en_service)

    if en_service:
        fin_prevue = en_secondes(en_service[0]["heure_appel"]) + moyenne
        if maintenant <= fin_prevue:
            cible = fin_prevue + en_attente * moyenne
            return devant, max(0, int(round(cible - maintenant))), False
        # Le service dépasse la durée moyenne : estimation figée
        return devant, int(en_attente * moyenne), True

    # Personne n'est servi : on part du dernier événement
    derniere_fin = db.execute(
        "SELECT MAX(heure_fin) FROM Ticket "
        "WHERE id_file = ? AND numero < ? AND heure_fin IS NOT NULL",
        (file_id, numero_limite),
    ).fetchone()[0]
    reference = cree
    if derniere_fin:
        reference = max(cree, en_secondes(derniere_fin))
    cible = reference + en_attente * moyenne
    return devant, max(0, int(round(cible - maintenant))), False


def charger_ticket(db, ticket_id):
    """Ticket avec le nom de sa file et de son commerce."""
    return db.execute(
        "SELECT Ticket.*, File.nom AS file_nom, File.duree_depart, "
        "Commerce.nom AS commerce_nom "
        "FROM Ticket "
        "JOIN File ON File.id = Ticket.id_file "
        "JOIN Commerce ON Commerce.id = File.id_commerce "
        "WHERE Ticket.id = ?",
        (ticket_id,),
    ).fetchone()


def calculer_etat(db, ticket):
    """État du ticket : statut, personnes devant, position, temps restant."""
    devant, reste, fige = 0, 0, False
    if ticket["statut"] == "en_attente":
        moyenne, _ = duree_moyenne(db, ticket["id_file"], ticket["duree_depart"])
        devant, reste, fige = estimer(
            db, ticket["id_file"], ticket["numero"],
            en_secondes(ticket["heure_creation"]), moyenne,
        )
    return {"statut": ticket["statut"], "devant": devant,
            "position": devant + 1, "reste": reste, "fige": fige}


@app.context_processor
def variables_communes():
    return {"LIBELLES": LIBELLES}


@app.template_filter("hms")
def filtre_hms(secondes):
    return formater_duree(max(0, secondes))


# ---------- Accueil, inscription, connexion ----------

@app.route("/")
def accueil():
    if "commerce_id" in session:
        return redirect(url_for("tableau_de_bord"))
    return redirect(url_for("connexion"))


@app.route("/inscription", methods=["GET", "POST"])
def inscription():
    if request.method == "POST":
        nom = request.form["nom"].strip()
        adresse = request.form["adresse"].strip()
        email = request.form["email"].strip().lower()
        mot_de_passe = request.form["mot_de_passe"]

        if not nom or not adresse or not email or not mot_de_passe:
            flash("Tous les champs sont obligatoires.")
        elif "@" not in email:
            flash("L'email n'est pas valide.")
        elif len(mot_de_passe) < 8:
            flash("Le mot de passe doit contenir au moins 8 caractères.")
        else:
            db = get_db()
            try:
                db.execute(
                    "INSERT INTO Commerce (nom, adresse, email, mot_de_passe_hache) "
                    "VALUES (?, ?, ?, ?)",
                    (nom, adresse, email, generate_password_hash(mot_de_passe)),
                )
                db.commit()
            except sqlite3.IntegrityError:
                flash("Cet email est déjà utilisé.")
            else:
                flash("Compte créé. Vous pouvez vous connecter.")
                return redirect(url_for("connexion"))
            finally:
                db.close()
    return render_template("inscription.html")


@app.route("/connexion", methods=["GET", "POST"])
def connexion():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        mot_de_passe = request.form["mot_de_passe"]

        db = get_db()
        commerce = db.execute(
            "SELECT * FROM Commerce WHERE email = ?", (email,)
        ).fetchone()
        db.close()

        if commerce and check_password_hash(commerce["mot_de_passe_hache"], mot_de_passe):
            session.clear()
            session["commerce_id"] = commerce["id"]
            session["commerce_nom"] = commerce["nom"]
            return redirect(url_for("tableau_de_bord"))
        flash("Email ou mot de passe incorrect.")
    return render_template("connexion.html")


@app.route("/deconnexion")
def deconnexion():
    session.clear()
    return redirect(url_for("connexion"))


# ---------- Tableau de bord et file (commerçant) ----------

@app.route("/tableau-de-bord")
@connexion_requise
def tableau_de_bord():
    """UC10 : le commerçant consulte sa file en cours."""
    ma_file = get_file(session["commerce_id"])
    if ma_file is None:
        return render_template("tableau_de_bord.html", ma_file=None)

    db = get_db()
    id_file = ma_file["id"]
    en_attente = db.execute(
        "SELECT COUNT(*) FROM Ticket WHERE id_file = ? AND statut = 'en_attente'",
        (id_file,),
    ).fetchone()[0]
    servis = db.execute(
        "SELECT COUNT(*) FROM Ticket WHERE id_file = ? AND statut = 'servi'",
        (id_file,),
    ).fetchone()[0]
    moyenne, reelle = duree_moyenne(db, id_file, ma_file["duree_depart"])
    en_cours = ticket_en_cours(db, id_file)
    tickets = db.execute(
        "SELECT * FROM ("
        "  SELECT id, numero, prenom, statut, "
        "         strftime('%H:%M', heure_creation, 'localtime') AS heure, "
        "         CASE WHEN statut = 'servi' THEN "
        "           CAST(ROUND((julianday(heure_fin) - julianday(heure_appel)) * 86400) AS INTEGER) "
        "         END AS duree "
        "  FROM Ticket WHERE id_file = ? ORDER BY numero DESC LIMIT 30"
        ") ORDER BY numero ASC",
        (id_file,),
    ).fetchall()
    db.close()

    return render_template(
        "tableau_de_bord.html", ma_file=ma_file, en_attente=en_attente,
        servis=servis, moyenne=moyenne, reelle=reelle,
        en_cours=en_cours, tickets=tickets,
    )


@app.route("/file/creer", methods=["GET", "POST"])
@connexion_requise
def creer_file():
    if get_file(session["commerce_id"]):
        flash("Vous avez déjà une file.")
        return redirect(url_for("tableau_de_bord"))

    if request.method == "POST":
        nom = request.form["nom"].strip()
        duree = request.form["duree_depart"].strip()

        if not nom:
            flash("Le nom du service est obligatoire.")
        else:
            try:
                duree = int(duree)
                if duree < 1:
                    raise ValueError
            except ValueError:
                duree = 10  # valeur par défaut si la durée est absente ou invalide

            db = get_db()
            db.execute(
                "INSERT INTO File (nom, duree_depart, statut, id_commerce) "
                "VALUES (?, ?, 'fermee', ?)",
                (nom, duree, session["commerce_id"]),
            )
            db.commit()
            db.close()
            flash("File créée. Elle est fermée : ouvrez-la quand vous êtes prêt.")
            return redirect(url_for("tableau_de_bord"))
    return render_template("creer_file.html")


@app.route("/file/statut", methods=["POST"])
@connexion_requise
def changer_statut():
    ma_file = get_file(session["commerce_id"])
    if not ma_file:
        return redirect(url_for("creer_file"))

    nouveau = "fermee" if ma_file["statut"] == "ouverte" else "ouverte"
    db = get_db()
    db.execute("UPDATE File SET statut = ? WHERE id = ?", (nouveau, ma_file["id"]))
    db.commit()
    db.close()
    flash("La file est maintenant " + ("ouverte." if nouveau == "ouverte" else "fermée."))
    return redirect(url_for("tableau_de_bord"))


@app.route("/file/appeler", methods=["POST"])
@connexion_requise
def appeler_suivant():
    """UC11 : le commerçant appelle le client suivant."""
    ma_file = get_file(session["commerce_id"])
    if not ma_file:
        return redirect(url_for("creer_file"))

    db = get_db()
    if ticket_en_cours(db, ma_file["id"]):
        flash("Un service est déjà en cours : clôturez-le d'abord.")
    else:
        suivant = db.execute(
            "SELECT id, numero, prenom FROM Ticket "
            "WHERE id_file = ? AND statut = 'en_attente' "
            "ORDER BY numero ASC LIMIT 1",
            (ma_file["id"],),
        ).fetchone()
        if suivant is None:
            flash("Aucun client en attente.")
        else:
            db.execute(
                "UPDATE Ticket SET statut = 'appele', heure_appel = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (suivant["id"],),
            )
            db.commit()
            flash(f"Ticket n° {suivant['numero']} ({suivant['prenom']}) appelé.")
    db.close()
    return redirect(url_for("tableau_de_bord"))


@app.route("/ticket/<int:ticket_id>/cloturer", methods=["POST"])
@connexion_requise
def cloturer_ticket(ticket_id):
    """UC12 : le commerçant marque le ticket appelé comme servi ou absent."""
    resultat = request.form.get("resultat")
    ma_file = get_file(session["commerce_id"])
    if resultat not in ("servi", "absent") or ma_file is None:
        return redirect(url_for("tableau_de_bord"))

    db = get_db()
    # On vérifie que le ticket appartient bien à la file de ce commerçant
    ticket = db.execute(
        "SELECT * FROM Ticket WHERE id = ? AND id_file = ?",
        (ticket_id, ma_file["id"]),
    ).fetchone()

    if ticket is None or ticket["statut"] != "appele":
        flash("Ce ticket ne peut pas être clôturé.")
    else:
        db.execute(
            "UPDATE Ticket SET statut = ?, heure_fin = CURRENT_TIMESTAMP WHERE id = ?",
            (resultat, ticket_id),
        )
        db.commit()
        if resultat == "servi":
            moyenne, _ = duree_moyenne(db, ma_file["id"], ma_file["duree_depart"])
            flash(f"Ticket n° {ticket['numero']} servi. "
                  f"Nouvelle durée moyenne : {formater_duree(moyenne)}.")
        else:
            flash(f"Ticket n° {ticket['numero']} marqué absent. "
                  "Il n'entre pas dans la durée moyenne.")
    db.close()
    return redirect(url_for("tableau_de_bord"))


# ---------- QR code (commerçant) ----------

def adresse_file(file_id):
    """Adresse de la page client de la file, contenue dans le QR code.

    On peut choisir l'adresse du site avec ?base=... (utile pour que le
    QR code fonctionne sur un téléphone).
    """
    base = request.args.get("base", "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = request.host_url.rstrip("/")
    return base, base + url_for("page_file", file_id=file_id)


@app.route("/file/qrcode")
@connexion_requise
def page_qrcode():
    """UC13 : page qui affiche le QR code de la file."""
    ma_file = get_file(session["commerce_id"])
    if not ma_file:
        flash("Créez d'abord votre file.")
        return redirect(url_for("creer_file"))
    base, adresse = adresse_file(ma_file["id"])
    return render_template("qrcode.html", ma_file=ma_file,
                           base=base, adresse=adresse)


@app.route("/file/qrcode.png")
@connexion_requise
def image_qrcode():
    """Image PNG du QR code (affichée dans la page ou téléchargée)."""
    ma_file = get_file(session["commerce_id"])
    if not ma_file:
        return redirect(url_for("creer_file"))
    _, adresse = adresse_file(ma_file["id"])

    tampon = io.BytesIO()
    segno.make(adresse, error="m").save(tampon, kind="png", scale=10, border=2)
    tampon.seek(0)
    return send_file(
        tampon,
        mimetype="image/png",
        as_attachment=bool(request.args.get("telecharger")),
        download_name="qrcode-file.png",
    )


# ---------- Statistiques (commerçant) ----------

PERIODES = {
    "jour": ("Aujourd’hui", "-0 days"),
    "7": ("7 jours", "-6 days"),
    "30": ("30 jours", "-29 days"),
}


@app.route("/statistiques")
@connexion_requise
def statistiques():
    """UC14 : le commerçant consulte les statistiques de sa file."""
    ma_file = get_file(session["commerce_id"])
    if not ma_file:
        flash("Créez d'abord votre file.")
        return redirect(url_for("creer_file"))

    periode = request.args.get("periode", "jour")
    if periode not in PERIODES:
        periode = "jour"

    # Tickets de cette file, créés depuis le début de la période (heure locale)
    filtre = ("id_file = ? "
              "AND date(heure_creation, 'localtime') >= date('now', 'localtime', ?)")
    params = (ma_file["id"], PERIODES[periode][1])

    db = get_db()
    lignes = db.execute(
        "SELECT statut, COUNT(*) AS n FROM Ticket WHERE " + filtre + " GROUP BY statut",
        params,
    ).fetchall()
    comptes = {ligne["statut"]: ligne["n"] for ligne in lignes}

    attente = db.execute(
        "SELECT AVG((julianday(heure_appel) - julianday(heure_creation)) * 86400) "
        "FROM Ticket WHERE " + filtre + " AND heure_appel IS NOT NULL",
        params,
    ).fetchone()[0]

    service = db.execute(
        "SELECT AVG((julianday(heure_fin) - julianday(heure_appel)) * 86400) "
        "FROM Ticket WHERE " + filtre + " AND statut = 'servi' "
        "AND heure_appel IS NOT NULL AND heure_fin IS NOT NULL",
        params,
    ).fetchone()[0]

    heures = db.execute(
        "SELECT CAST(strftime('%H', heure_creation, 'localtime') AS INTEGER) AS h, "
        "COUNT(*) AS n FROM Ticket WHERE " + filtre + " GROUP BY h",
        params,
    ).fetchall()
    db.close()

    # Graphique : nombre de clients par heure, de la première à la dernière heure active
    par_heure = {ligne["h"]: ligne["n"] for ligne in heures}
    barres, pointe = [], []
    if par_heure:
        maxi = max(par_heure.values())
        for h in range(min(par_heure), max(par_heure) + 1):
            n = par_heure.get(h, 0)
            barres.append({"h": f"{h:02d}h", "n": n, "pct": round(100 * n / maxi)})
            if n == maxi:
                pointe.append(f"{h:02d}h–{h + 1:02d}h")

    return render_template(
        "statistiques.html", ma_file=ma_file, periode=periode, periodes=PERIODES,
        total=sum(comptes.values()),
        servis=comptes.get("servi", 0),
        absents=comptes.get("absent", 0),
        annules=comptes.get("annule", 0),
        attente=None if attente is None else int(round(attente)),
        service=None if service is None else int(round(service)),
        barres=barres, pointe=pointe,
    )


# ---------- Côté client : page de la file et ticket ----------

@app.route("/f/<int:file_id>")
def page_file(file_id):
    """UC1 : page d'accueil de la file, vue par le client."""
    db = get_db()
    ma_file = db.execute(
        "SELECT File.*, Commerce.nom AS commerce_nom "
        "FROM File JOIN Commerce ON Commerce.id = File.id_commerce "
        "WHERE File.id = ?",
        (file_id,),
    ).fetchone()
    if ma_file is None:
        db.close()
        return render_template("file_introuvable.html"), 404

    moyenne, _ = duree_moyenne(db, file_id, ma_file["duree_depart"])
    en_attente, reste, _ = estimer(db, file_id, 10**9, time.time(), moyenne)
    db.close()

    return render_template("page_file.html", f=ma_file,
                           en_attente=en_attente, attente=formater_duree(reste))


@app.route("/f/<int:file_id>/ticket", methods=["POST"])
def prendre_ticket(file_id):
    """UC2 : le client prend un ticket."""
    db = get_db()
    ma_file = db.execute("SELECT * FROM File WHERE id = ?", (file_id,)).fetchone()
    if ma_file is None:
        db.close()
        return render_template("file_introuvable.html"), 404

    # Cas particulier : la file est fermée
    if ma_file["statut"] != "ouverte":
        db.close()
        flash("La file est fermée : impossible de prendre un ticket.")
        return redirect(url_for("page_file", file_id=file_id))

    # Cas particulier : ce téléphone a déjà un ticket actif dans cette file
    ancien_id = session.get("ticket_id")
    if ancien_id:
        actif = db.execute(
            "SELECT id FROM Ticket "
            "WHERE id = ? AND id_file = ? AND statut IN ('en_attente', 'appele')",
            (ancien_id, file_id),
        ).fetchone()
        if actif:
            db.close()
            flash("Vous avez déjà un ticket actif.")
            return redirect(url_for("suivi_ticket", ticket_id=ancien_id))

    prenom = request.form.get("prenom", "").strip()[:50]

    try:
        # BEGIN IMMEDIATE bloque les autres écritures pendant qu'on calcule le numéro :
        # deux clients simultanés ne peuvent donc pas obtenir le même numéro.
        db.execute("BEGIN IMMEDIATE")
        dernier = db.execute(
            "SELECT COALESCE(MAX(numero), 0) FROM Ticket WHERE id_file = ?",
            (file_id,),
        ).fetchone()[0]
        numero = dernier + 1
        if not prenom:
            prenom = f"Client {numero}"
        curseur = db.execute(
            "INSERT INTO Ticket (numero, prenom, statut, id_file) "
            "VALUES (?, ?, 'en_attente', ?)",
            (numero, prenom, file_id),
        )
        db.commit()
        ticket_id = curseur.lastrowid
    finally:
        db.close()

    session["ticket_id"] = ticket_id
    return redirect(url_for("suivi_ticket", ticket_id=ticket_id))


@app.route("/ticket/<int:ticket_id>")
def suivi_ticket(ticket_id):
    """UC3 : page de suivi du ticket (mise à jour en direct par JavaScript)."""
    db = get_db()
    ticket = charger_ticket(db, ticket_id)
    if ticket is None:
        db.close()
        return render_template("file_introuvable.html"), 404
    etat = calculer_etat(db, ticket)
    db.close()
    return render_template("suivi_ticket.html", t=ticket, devant=etat["devant"],
                           reste=etat["reste"], fige=etat["fige"])


@app.route("/ticket/<int:ticket_id>/etat")
def etat_ticket(ticket_id):
    """État du ticket en JSON : la page le demande toutes les 5 secondes."""
    db = get_db()
    ticket = charger_ticket(db, ticket_id)
    if ticket is None:
        db.close()
        return jsonify({"erreur": "introuvable"}), 404
    etat = calculer_etat(db, ticket)
    db.close()
    return jsonify(etat)


@app.route("/ticket/<int:ticket_id>/annuler", methods=["POST"])
def annuler_ticket(ticket_id):
    """UC5 : le client annule son ticket (seulement s'il est encore en attente)."""
    if session.get("ticket_id") != ticket_id:
        flash("Vous ne pouvez annuler que votre propre ticket.")
        return redirect(url_for("suivi_ticket", ticket_id=ticket_id))

    db = get_db()
    ticket = db.execute("SELECT * FROM Ticket WHERE id = ?", (ticket_id,)).fetchone()
    if ticket is None:
        db.close()
        return render_template("file_introuvable.html"), 404

    if ticket["statut"] != "en_attente":
        flash("Ce ticket ne peut plus être annulé (déjà appelé ou terminé).")
    else:
        # heure_fin enregistre le moment de l'annulation : les clients derrière
        # voient leur estimation diminuer à partir de cet instant.
        db.execute(
            "UPDATE Ticket SET statut = 'annule', heure_fin = CURRENT_TIMESTAMP "
            "WHERE id = ? AND statut = 'en_attente'",
            (ticket_id,),
        )
        db.commit()
        flash("Votre ticket est annulé.")
    db.close()
    return redirect(url_for("suivi_ticket", ticket_id=ticket_id))


@app.route("/sw.js")
def service_worker():
    """Petit « service worker » : nécessaire pour afficher les notifications sur mobile."""
    code = (
        "self.addEventListener('install', function (e) { self.skipWaiting(); });\n"
        "self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });\n"
        "self.addEventListener('notificationclick', function (e) {\n"
        "  e.notification.close();\n"
        "  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true })\n"
        "    .then(function (l) { if (l.length) { return l[0].focus(); } }));\n"
        "});\n"
    )
    reponse = Response(code, mimetype="application/javascript")
    reponse.headers["Cache-Control"] = "no-cache"
    return reponse


if __name__ == "__main__":
    app.run(debug=True)
