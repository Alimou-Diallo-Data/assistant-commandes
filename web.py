"""Site local : espace client et espace employé."""

import argparse
import hmac
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import date, datetime, timedelta
from difflib import get_close_matches
from functools import wraps

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import base
import livraison
import postes
import statistiques
import suivi
from alertes import courriel_actif, envoyer_courriel, signaler_demande, trouver_type
from coffre import lire_secret
from main import (
    ERREURS_ATTENDUES,
    chercher_commande_mcp,
    executer_agent,
    expliquer_erreur,
    extraire_references,
    formater_date,
)

PORT = 5000
NOM_SERVICE = "Comptoir des colis"
STATUTS = ("en préparation", "expédiée", "livrée")
DOMAINES = (
    "gmail.com", "hotmail.com", "hotmail.ca", "outlook.com", "live.ca", "yahoo.com", "yahoo.ca",
    "yahoo.fr", "icloud.com", "videotron.ca", "bell.net", "sympatico.ca",
)
LONGUEUR_MESSAGE = 500
LONGUEUR_MOT_DE_PASSE = 8
DUREE_CODE = timedelta(hours=24)
ESSAIS_PERMIS, MESSAGES_PERMIS, SUGGESTIONS_PERMISES, PERIODE_ESSAIS = 5, 30, 150, 600
CONVERSATIONS_GARDEES = 500
LIVRAISON_MAX = timedelta(days=365)
COURRIEL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>.]+")
SUJET_COMMANDE = re.compile(r"\b(?:colis|commande|article|reçu)", re.IGNORECASE)
VEUT_COMMANDER = re.compile(
    r"\b(?:veux|voudrais|aimerais|souhaite|peux|puis-je|comment)\s+(?:\w+\s+)?"
    r"(?:commander|(?:passer|faire|créer|placer)\s+(?:une?\s+)?(?:nouvelle\s+)?commande)\b",
    re.IGNORECASE,
)
AMORCES = (
    "Où est mon colis ?", "Je veux commander", "Je veux être remboursé",
    "Je veux parler à quelqu’un",
)
conversations: dict[str, dict] = {}
essais: dict[str, deque] = defaultdict(deque)
envois_recus: deque[str] = deque(maxlen=200)


def moment(texte: str) -> str:
    """« aujourd'hui à 18 h 25 » plutôt que « 2026-12-27 18:25 »."""
    quand = datetime.fromisoformat(texte)
    ecart = (date.today() - quand.date()).days
    jour = {-1: "demain", 0: "aujourd’hui", 1: "hier"}.get(ecart)
    jour = jour or f"le {formater_date(quand.date().isoformat())}"
    heure = f"à {quand.hour} h {quand.minute:02}".replace(" ", "\N{NO-BREAK SPACE}")
    return f"{jour} {heure}"


def peut_decider(employe: dict | None, demande: dict) -> bool:
    """Personne ne juge sa propre demande."""
    return bool(employe) and employe["courriel"].lower() != demande["courriel_client"].lower()


def minutes_avant_relais(demande: dict) -> int:
    if demande["courriel"].lower() == demande["courriel_client"].lower():
        return 0
    limite = datetime.fromisoformat(demande["confiee_le"]) + suivi.DELAI_RELAIS
    return max(0, -((datetime.now() - limite) // timedelta(minutes=1)))


class IdentiteRequise(Exception):
    """Il faut savoir qui écrit avant d'aller plus loin."""

    def __init__(self, besoin: str) -> None:
        super().__init__(besoin)
        self.besoin = besoin  # « commande » ou « contact »


def limite_atteinte(formulaire: str, permis: int) -> bool:
    recents = essais[f"{formulaire} {request.remote_addr}"]
    while recents and time.monotonic() - recents[0] > PERIODE_ESSAIS:
        recents.popleft()
    if len(recents) >= permis:
        return True
    recents.append(time.monotonic())
    return False


def trop_d_essais(formulaire: str, permis: int = ESSAIS_PERMIS) -> bool:
    """Freine quelqu'un qui devinerait des numéros ou le mot de passe."""
    if limite := limite_atteinte(formulaire, permis):
        flash("Trop d’essais. Réessayez dans dix minutes.")
    return limite


def lire_courriel() -> str | None:
    """Refuse une adresse mal écrite et fait confirmer un domaine douteux, comme gamil.com."""
    courriel = request.form.get("courriel", "").strip()
    if not re.fullmatch(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+", courriel):
        flash("Ce courriel n’a pas l’air valide.")
        return None
    domaine = courriel.rsplit("@", 1)[1].lower()
    proches = get_close_matches(domaine, DOMAINES, n=1, cutoff=0.8)
    confirme = request.form.get("confirme", "").strip() == courriel
    if domaine not in DOMAINES and proches and not confirme:
        flash(f"« {domaine} » ressemble à « {proches[0]} ». Corrigez, ou renvoyez pour confirmer.")
        return None
    return courriel


def employe_connecte() -> dict | None:
    """Relu à chaque page : retirer un accès déconnecte aussitôt l'employé."""
    trouves = base.lire("SELECT * FROM employes WHERE id = ?", session.get("employe", 0))
    valide = trouves and trouves[0]["mot_de_passe"] and (
        trouves[0]["mot_de_passe"][-16:] == session.get("acces")
    )
    return trouves[0] if valide else None


def reserve(responsable: bool = False, employe: bool = False) -> Callable:
    def decorer(vue: Callable) -> Callable:
        @wraps(vue)
        def verifiee(*args, **kwargs):
            compte = employe_connecte()
            if compte and compte["code_expire"]:
                return redirect(url_for("choisir_mot_de_passe"))
            if (responsable and session.get("responsable")) or (employe and compte):
                return vue(*args, **kwargs)
            if compte or session.get("responsable"):
                abort(403, "Ce compte ne donne pas accès à cette page.")
            return redirect(url_for("connexion_personnel"))
        return verifiee
    return decorer


def ouvrir_session_employe(employe: dict) -> None:
    session.clear()
    session["employe"], session["acces"] = employe["id"], employe["mot_de_passe"][-16:]


def verifier_employe(courriel: str, mot_de_passe: str) -> dict | None:
    trouves = base.lire("SELECT * FROM employes WHERE courriel = ?", courriel)
    if not trouves or not trouves[0]["mot_de_passe"]:
        return None
    employe = trouves[0]
    if employe["code_expire"] and employe["code_expire"] < f"{datetime.now():%Y-%m-%d %H:%M}":
        return None
    return employe if check_password_hash(employe["mot_de_passe"], mot_de_passe) else None


def donner_acces(employe: dict) -> None:
    """Envoie un code temporaire. L'employé choisit ensuite son propre mot de passe."""
    code = secrets.token_hex(5)
    base.modifier(
        "UPDATE employes SET mot_de_passe = ?, code_expire = ? WHERE id = ?",
        generate_password_hash(code), f"{datetime.now() + DUREE_CODE:%Y-%m-%d %H:%M}",
        employe["id"],
    )
    if courriel_actif():
        try:
            envoyer_courriel(
                employe["courriel"], f"Votre accès au {NOM_SERVICE}",
                f"Bonjour {employe['nom']},\n\nVotre code d'accès est : {code}\n\nIl est valable "
                "24 heures. Vous choisirez votre mot de passe à la première connexion.",
            )
            flash(f"Un code d’accès est parti vers {employe['courriel']}.")
            return
        except OSError:
            pass
    flash(f"Courriel non envoyé. Donnez ce code à {employe['nom']} : {code} (valable 24 heures).")


def ouvrir_conversation() -> dict:
    """Accessible à tous : le client n'est identifié que si sa question le demande."""
    identifiant = session.setdefault("conversation", secrets.token_hex(16))
    if identifiant not in conversations:
        while len(conversations) >= CONVERSATIONS_GARDEES:
            conversations.pop(next(iter(conversations)))
        conversations[identifiant] = {
            "messages": [], "depart": "", "precedents": [], "question": "",
            "besoin": "", "commande": "", "courriel": "", "motif": "", "achat": False,
        }
    return conversations[identifiant]


def noter_message(conversation: dict, message: str) -> None:
    """Retient le numéro et le courriel donnés en passant, pour ne pas les redemander."""
    if courriel := COURRIEL.search(message):
        conversation["courriel"] = courriel[0]
    texte = COURRIEL.sub(" ", message).strip()
    if len(references := extraire_references(texte)) == 1:
        [conversation["commande"]] = references
    if conversation["besoin"]:
        conversation["depart"] = f"{conversation['depart']} {texte}".strip()
    elif conversation["question"]:
        # Après une question de l'agent, le message du client est la réponse attendue.
        conversation["precedents"].append((conversation["question"], texte))
        conversation["question"] = ""
    else:
        conversation |= {"depart": texte, "precedents": []}


def demander_identite(conversation: dict, besoin: str) -> str:
    conversation["besoin"] = besoin
    if besoin == "contact":
        return "Un employé peut vous répondre. À quelle adresse doit-il vous écrire ?"
    if conversation["commande"]:
        return f"Pour ouvrir {conversation['commande']}, il me faut le courriel de la commande."
    return "Je m’en occupe. Donnez-moi votre numéro de commande et le courriel utilisé."


def repondre(cle: str, client: dict | None, conversation: dict, mcp: bool) -> str:
    """Le client ne peut consulter que ses propres commandes."""
    permises = [c["numero"] for c in base.commandes_du_client(client["id"])] if client else []
    precedents = conversation["precedents"]
    texte = " ".join([conversation["depart"], *(r for _, r in precedents)])
    citees = extraire_references(texte) & set(permises)
    # Il ne manquait que la commande concernée : inutile de repasser par le modèle.
    if (motif := conversation["motif"]) and client and len(citees) == 1:
        conversation["motif"] = ""
        return transmettre(motif, texte, client, citees.pop())
    conversation["motif"] = ""
    # Une seule commande : elle répond d'avance à la question « laquelle ? ».
    reponses = [f"Ma commande est {permises[0]}."] if len(permises) == 1 and not citees else []

    def rechercher(numero: str) -> dict | None:
        if client is None:
            raise IdentiteRequise("commande")
        if numero not in permises:
            return None
        return chercher_commande_mcp(numero) if mcp else base.charger_commandes().get(numero)

    reponse = executer_agent(
        cle, conversation["depart"], rechercher, lambda _: reponses.pop() if reponses else "",
        precedents, permises,
    )
    if reponse.action == "brouillon":
        return reponse.texte
    if reponse.action == "precision":
        if client is None:
            raise IdentiteRequise("commande")
        conversation["question"] = reponse.texte
        return reponse.texte

    a_decider = trouver_type(f"{reponse.texte} {texte}")
    if client is None:
        sur_commande = a_decider or conversation["commande"] or SUJET_COMMANDE.search(texte)
        raise IdentiteRequise("commande" if sur_commande else "contact")
    if len(permises) == 1:
        citees = set(permises)
    elif a_decider and not citees:
        conversation["motif"] = reponse.texte
        conversation["question"] = "Pour quelle commande ?"
        return conversation["question"]
    return transmettre(
        reponse.texte, texte, client, citees.pop() if len(citees) == 1 else "non précisée"
    )


def transmettre(motif: str, texte: str, client: dict, commande: str = "non précisée") -> str:
    demande = signaler_demande(motif, texte, client | {"commande": commande})
    suite = " Vous allez recevoir un courriel." if demande["client_prevenu"] else ""
    return f"Un employé va s’occuper de votre demande {demande['numero']}.{suite}"


def creer_site(cle: str, mcp: bool = True) -> Flask:
    site = Flask(__name__)
    site.config.update(
        SECRET_KEY=secrets.token_hex(32), SESSION_COOKIE_SAMESITE="Strict",
        MAX_CONTENT_LENGTH=16_384, TRUSTED_HOSTS=["127.0.0.1", "localhost"],
    )
    site.add_template_filter(formater_date, "date_lisible")
    site.add_template_filter(moment, "moment")
    for filtre in (
        livraison.formater_adresse, livraison.carte, livraison.itineraire, livraison.est_gps
    ):
        site.add_template_filter(filtre)

    @site.before_request
    def verifier_formulaire():
        """Refuse un formulaire envoyé depuis un autre site."""
        attendu = session.setdefault("formulaire", secrets.token_hex(16))
        recu = request.form.get("formulaire", "")
        if request.method == "POST" and not hmac.compare_digest(attendu, recu):
            abort(400, "Formulaire expiré. Rechargez la page.")

    @site.context_processor
    def variables_communes():
        return {
            "formulaire": session.get("formulaire"), "service": NOM_SERVICE,
            "courriels_actifs": courriel_actif(), "compte": employe_connecte(),
            "responsable": session.get("responsable"), "provinces": livraison.PROVINCES,
            "suggestions": postes.actif(),
        }

    def client_connecte() -> dict | None:
        trouves = base.lire("SELECT * FROM clients WHERE id = ?", session.get("client", 0))
        return trouves[0] if trouves else None

    def avancer(conversation: dict) -> None:
        """Ajoute la réponse de l'assistant à la conversation."""
        try:
            texte = repondre(cle, client_connecte(), conversation, mcp)
        except IdentiteRequise as manque:
            texte = demander_identite(conversation, manque.besoin)
        except ERREURS_ATTENDUES as erreur:
            print(expliquer_erreur(erreur), file=sys.stderr)
            texte = "Je n’arrive pas à répondre pour le moment. Réessayez dans une minute."
        conversation["messages"].append(("assistant", texte))

    def identifier(conversation: dict) -> bool:
        """Vérifie le numéro et le courriel, puis reprend la question laissée en suspens."""
        client = base.trouver_client({conversation["commande"]})
        if not client or client["courriel"].lower() != conversation["courriel"].lower():
            return False
        identifiant = session["conversation"]
        session.clear()
        session["client"], session["conversation"] = client["id"], identifiant
        conversation["besoin"] = ""
        if conversation["depart"]:
            avancer(conversation)
        return True

    def choix_proposes(conversation: dict) -> list[str]:
        """Boutons pour répondre sans rien retaper."""
        client = client_connecte()
        if client and conversation["question"]:
            commandes = [c["numero"] for c in base.commandes_du_client(client["id"])]
            return commandes if len(commandes) > 1 else []
        return [] if conversation["messages"] else list(AMORCES)

    @site.get("/")
    def accueil():
        conversation, client = ouvrir_conversation(), client_connecte()
        if request.args.get("voir") and not client and not conversation["besoin"]:
            conversation["besoin"] = "commande"
        page = {"conversation": conversation, "choix": choix_proposes(conversation)}
        if not client:
            return render_template("accueil.html", longueur=LONGUEUR_MESSAGE, **page)
        return render_template(
            "client.html", client=client, commandes=base.commandes_du_client(client["id"]),
            demandes=base.demandes_du_client(client), longueur=LONGUEUR_MESSAGE, **page,
        )

    @site.get("/adresses")
    def suggerer_adresses():
        """Passe par le serveur : la clé de Postes Canada n'arrive jamais dans le navigateur."""
        # Un autre site ne peut pas ajouter cet en-tête, donc pas dépenser les recherches.
        if not request.headers.get("X-Fragment") or not postes.actif():
            abort(404)
        if limite_atteinte("adresses", SUGGESTIONS_PERMISES):
            abort(429)
        try:
            if identifiant := request.args.get("choix"):
                session["adresse_choisie"] = postes.detailler(identifiant)
                return session["adresse_choisie"]
            recherche = request.args.get("q", "").strip()[:120]
            return postes.suggerer(recherche, request.args.get("dans", "")) if recherche else []
        except postes.ERREURS as erreur:
            print(f"Suggestions : {type(erreur).__name__} {erreur}", file=sys.stderr)
            abort(502)

    @site.route("/commander", methods=["GET", "POST"])
    def commander():
        client = client_connecte()
        if request.method == "POST" and not trop_d_essais("commander"):
            if enregistrer_achat(client):
                return redirect(url_for("accueil"))
        # Une adresse déjà donnée n'est pas redemandée.
        connues = [c for c in base.commandes_du_client(client["id"]) if c["adresse"]] if (
            client) else []
        derniere = max(connues, key=lambda c: c["creee_le"], default={}) | {"contenu": ""}
        return render_template(
            "commander.html", client=client, saisie=request.form or derniere,
            envoi=secrets.token_hex(8),
        )

    @site.get("/mes-colis/<numero>")
    def position_du_colis(numero: str):
        client = client_connecte()
        commandes = base.commandes_du_client(client["id"]) if client else []
        for commande in commandes:
            if commande["numero"] == numero:
                return render_template("carte.html", c=commande)
        abort(404)

    @site.get("/mes-demandes")
    def mes_demandes():
        if not (client := client_connecte()):
            abort(403)
        return render_template(
            "mes_demandes.html", demandes=base.demandes_du_client(client)
        )

    @site.post("/identification")
    def identification():
        conversation = ouvrir_conversation()
        numeros = extraire_references(request.form.get("commande", ""))
        if trop_d_essais("client") or not (courriel := lire_courriel()):
            return redirect(url_for("accueil"))
        conversation["courriel"] = courriel
        if conversation["besoin"] == "contact" and not numeros:
            nom = request.form.get("nom", "").strip()[:80] or "client"
            contact = {"nom": nom, "courriel": courriel}
            texte = transmettre("Question d’un visiteur", conversation["depart"], contact)
            conversation["messages"].append(("assistant", texte))
            conversation["besoin"] = ""
            return redirect(url_for("accueil"))
        conversation["commande"] = numeros.pop() if len(numeros) == 1 else ""
        if not identifier(conversation):
            conversation["besoin"] = "commande"
            flash("Ce numéro et ce courriel ne correspondent à aucune commande.")
        return redirect(url_for("accueil"))

    @site.post("/message")
    def message():
        conversation = ouvrir_conversation()
        texte = request.form.get("message", "").strip()[:LONGUEUR_MESSAGE]
        etait_client = client_connecte() is not None
        if not texte or trop_d_essais("messages", MESSAGES_PERMIS):
            return redirect(url_for("accueil"))
        conversation["messages"].append(("client", texte))
        conversation["achat"] = bool(VEUT_COMMANDER.search(texte))
        if conversation["achat"]:
            conversation |= {"besoin": "", "question": "", "motif": ""}
            conversation["messages"].append(
                ("assistant", "Avec plaisir. Il me faut votre adresse, dans ce court formulaire.")
            )
        else:
            noter_message(conversation, texte)
            complet = conversation["commande"] and conversation["courriel"]
            if etait_client or not (conversation["besoin"] or complet):
                avancer(conversation)
            elif not (complet and not trop_d_essais("client") and identifier(conversation)):
                sur_commande = conversation["commande"] or not conversation["besoin"]
                texte = demander_identite(
                    conversation, "commande" if sur_commande else conversation["besoin"]
                )
                if complet:
                    texte = "Ce numéro et ce courriel ne correspondent à aucune commande."
                    conversation["courriel"] = ""
                conversation["messages"].append(("assistant", texte))
        # Le navigateur affiche la suite sans recharger, sauf si le client vient d'être reconnu.
        if request.headers.get("X-Fragment") and etait_client == bool(client_connecte()):
            return render_template(
                "suite.html", conversation=conversation, choix=choix_proposes(conversation)
            )
        return redirect(url_for("accueil"))

    @site.post("/quitter")
    def quitter():
        conversations.pop(session.get("conversation"), None)
        session.clear()
        return redirect(url_for("accueil"))

    @site.route("/personnel/connexion", methods=["GET", "POST"])
    def connexion_personnel():
        if request.method == "POST" and not trop_d_essais("personnel"):
            employe = verifier_employe(
                request.form.get("courriel", "").strip(), request.form.get("mot_de_passe", "")
            )
            if employe:
                essais.pop(f"personnel {request.remote_addr}", None)
                ouvrir_session_employe(employe)
                return redirect(url_for("demandes"))
            flash("Courriel ou mot de passe refusé.")
        return render_template("connexion.html")

    @site.route("/personnel/responsable", methods=["GET", "POST"])
    def connexion_responsable():
        empreinte = lire_secret("MOT_DE_PASSE_PERSONNEL")
        if request.method == "POST" and empreinte and not trop_d_essais("responsable"):
            if check_password_hash(empreinte, request.form.get("mot_de_passe", "")):
                essais.pop(f"responsable {request.remote_addr}", None)
                session.clear()
                session["responsable"] = True
                return redirect(url_for("equipe"))
            flash("Mot de passe refusé.")
        return render_template("responsable.html", configure=bool(empreinte))

    @site.route("/personnel/mot-de-passe", methods=["GET", "POST"])
    def choisir_mot_de_passe():
        if not (employe := employe_connecte()):
            return redirect(url_for("connexion_personnel"))
        if request.method == "POST":
            nouveau = request.form.get("nouveau", "")
            if len(nouveau) < LONGUEUR_MOT_DE_PASSE:
                flash(f"Il faut au moins {LONGUEUR_MOT_DE_PASSE} caractères.")
            elif nouveau != request.form.get("confirmation"):
                flash("Les deux mots de passe sont différents.")
            else:
                employe["mot_de_passe"] = generate_password_hash(nouveau)
                base.modifier(
                    "UPDATE employes SET mot_de_passe = ?, code_expire = '' WHERE id = ?",
                    employe["mot_de_passe"], employe["id"],
                )
                ouvrir_session_employe(employe)
                flash("Mot de passe enregistré.")
                return redirect(url_for("demandes"))
        return render_template("mot_de_passe.html", longueur=LONGUEUR_MOT_DE_PASSE)

    @site.get("/personnel")
    @reserve(responsable=True, employe=True)
    def demandes():
        toutes = base.lire_demandes()[::-1]
        attente = [d for d in toutes if d["etat"] == "en attente"]
        delai = suivi.DELAI_RELAIS // timedelta(minutes=1)
        for demande in attente:
            demande["reste"] = minutes_avant_relais(demande)
            demande["permise"] = peut_decider(employe_connecte(), demande)
        fiches = {c["courriel"].lower(): c["id"] for c in base.lire("SELECT * FROM clients")}
        for demande in toutes:
            demande["fiche"] = fiches.get(demande["courriel_client"].lower())
        return render_template(
            "demandes.html", attente=attente, delai=delai,
            autres=[d for d in toutes if d["etat"] != "en attente"][:50],
        )

    @site.post("/personnel/demandes/<int:identifiant>")
    @reserve(employe=True)
    def trancher(identifiant: int):
        trouvees = base.lire_demandes("id = ?", identifiant)
        choix = request.form.get("choix")
        if not trouvees or choix not in suivi.DECISIONS:
            abort(400)
        numero, employe = trouvees[0]["numero"], employe_connecte()
        if not peut_decider(employe, trouvees[0]):
            flash("C’est votre propre demande : un collègue doit s’en occuper.")
        elif suivi.decider(trouvees[0], choix, employe["nom"]):
            flash(f"Demande {numero} {suivi.DECISIONS[choix]}.")
        else:
            flash(f"La demande {numero} a déjà été décidée.")
        return redirect(url_for("demandes"))

    @site.get("/personnel/livraisons")
    @reserve(responsable=True, employe=True)
    def livraisons():
        return render_template("livraisons.html", commandes=statistiques.lister("route"))

    @site.post("/personnel/livraisons/<numero>")
    @reserve(responsable=True, employe=True)
    def situer(numero: str):
        try:
            position = livraison.lire_position(request.form.get("position", ""))
        except ValueError as erreur:
            flash(str(erreur))
        else:
            if base.situer_colis(numero, position):
                flash(f"Position de {numero} mise à jour. Le client la voit sur sa page.")
            else:
                flash(f"{numero} n’est pas en cours de livraison.")
        return redirect(url_for("livraisons"))

    @site.post("/personnel/disponibilite")
    @reserve(employe=True)
    def changer_ma_disponibilite():
        base.modifier(
            "UPDATE employes SET disponible = NOT disponible WHERE id = ?", session["employe"]
        )
        return redirect(url_for("demandes"))

    @site.route("/personnel/equipe", methods=["GET", "POST"])
    @reserve(responsable=True)
    def equipe():
        if request.method == "POST":
            nom = request.form.get("nom", "").strip()
            debut, fin = request.form.get("debut") or "00:00", request.form.get("fin") or "24:00"
            if debut >= fin:
                flash("L’heure de fin doit être après l’heure de début.")
            elif nom and (courriel := lire_courriel()):
                try:
                    identifiant = base.ajouter(
                        "employes", nom=nom, courriel=courriel, debut=debut, fin=fin
                    )
                    donner_acces({"id": identifiant, "nom": nom, "courriel": courriel})
                    return redirect(url_for("equipe"))
                except sqlite3.IntegrityError:
                    flash("Ce courriel est déjà dans l’équipe.")
        employes = base.lire("SELECT * FROM employes ORDER BY nom COLLATE NOCASE")
        return render_template("equipe.html", employes=employes, saisie=request.form)

    @site.post("/personnel/equipe/<int:identifiant>/<action>")
    @reserve(responsable=True)
    def changer_employe(identifiant: int, action: str):
        if action == "disponibilite":
            base.modifier(
                "UPDATE employes SET disponible = NOT disponible WHERE id = ?", identifiant
            )
        elif action == "acces":
            for employe in base.lire("SELECT * FROM employes WHERE id = ?", identifiant):
                donner_acces(employe)
        elif action == "supprimer":
            base.modifier("DELETE FROM employes WHERE id = ?", identifiant)
        return redirect(url_for("equipe"))

    @site.get("/personnel/activite")
    @reserve(responsable=True)
    def activite():
        genre = request.args.get("periode")
        genre = genre if genre in ("jour", "mois", "annee") else "mois"
        try:
            jour = date.fromisoformat(request.args.get("date", ""))
        except ValueError:
            jour = base.aujourd_hui()
        jour = min(max(jour, date(2000, 1, 1)), base.aujourd_hui())
        debut, fin, nom = statistiques.trouver_periode(genre, jour)
        return render_template(
            "activite.html", genre=genre, jour=jour, nom=nom, debut=debut,
            avant=debut - timedelta(days=1), apres=fin if fin <= base.aujourd_hui() else None,
            aujourd_hui=base.aujourd_hui(), etats=statistiques.compter_etats(),
            total=statistiques.compter(debut, fin),
            details=statistiques.detailler(genre, debut, fin),
            clients=statistiques.compter_par_client(debut, fin),
            commandes=statistiques.lister(debut=debut, fin=fin) if genre == "jour" else [],
            sans_date=len(base.lire("SELECT 1 FROM commandes WHERE creee_le = ''")),
        )

    @site.get("/personnel/commandes")
    @reserve(responsable=True)
    def commandes():
        etat = request.args.get("etat")
        etat = etat if etat in statistiques.ETATS else "préparation"
        return render_template(
            "commandes.html", etat=etat, etats=statistiques.compter_etats(),
            commandes=statistiques.lister(etat),
        )

    @site.route("/personnel/clients", methods=["GET", "POST"])
    @reserve(responsable=True)
    def clients():
        if request.method == "POST" and enregistrer_commande():
            return redirect(url_for("clients"))
        fiches = base.lire("SELECT * FROM clients ORDER BY nom COLLATE NOCASE")
        for fiche in fiches:
            fiche["commandes"] = base.commandes_du_client(fiche["id"])
        return render_template(
            "clients.html", clients=fiches, statuts=STATUTS, saisie=request.form,
            date_min=base.aujourd_hui(), date_max=base.aujourd_hui() + LIVRAISON_MAX,
            envoi=secrets.token_hex(8),
        )

    @site.get("/personnel/clients/<int:identifiant>")
    @reserve(responsable=True, employe=True)
    def fiche_client(identifiant: int):
        trouves = base.lire("SELECT * FROM clients WHERE id = ?", identifiant)
        if not trouves:
            abort(404)
        return render_template(
            "fiche.html", client=trouves[0], commandes=base.commandes_du_client(identifiant),
            demandes=base.demandes_du_client(trouves[0]), statuts=STATUTS,
            date_max=base.aujourd_hui() + LIVRAISON_MAX,
        )

    @site.post("/personnel/commandes/<numero>")
    @reserve(responsable=True)
    def modifier_commande(numero: str):
        trouvees = base.lire(
            "SELECT commandes.*, nom, courriel FROM commandes "
            "JOIN clients ON clients.id = client_id WHERE numero = ?", numero
        )
        if not trouvees:
            abort(404)
        [commande] = trouvees
        if request.form.get("action") == "renvoyer":
            envoi = envoyer_numero(commande, commande["nom"], commande["courriel"])
            flash(f"Numéro {numero}. {envoi or 'Un courriel est parti au client.'}")
        elif request.form.get("action") == "adresse":
            if (adresse := lire_formulaire_livraison(obligatoire=False)) is not None:
                verifier_adresse(adresse)
                base.changer_livraison(numero, adresse)
                flash(f"L’adresse de {numero} est à jour.")
        elif etat := lire_etat_commande(commande):
            change = base.changer_commande(numero, *etat)
            flash(f"{numero} est à jour." if change else f"Rien n’a changé pour {numero}.")
        return redirect(url_for("fiche_client", identifiant=commande["client_id"]))

    @site.post("/personnel/clients/<int:identifiant>/supprimer")
    @reserve(responsable=True)
    def supprimer_client(identifiant: int):
        base.supprimer_client(identifiant)
        return redirect(url_for("clients"))

    return site


def lire_date_prevue(saisie: str | None, statut: str) -> date | None:
    """Une livraison à venir ne peut pas être prévue dans le passé."""
    if not saisie or statut == "livrée":
        return None
    try:
        jour = date.fromisoformat(saisie)
    except ValueError:
        raise ValueError("Date non reconnue.") from None
    if jour < base.aujourd_hui():
        raise ValueError(
            f"Le {formater_date(saisie)} est déjà passé. Choisissez une date à partir "
            "d’aujourd’hui, ou le statut « livrée » si le colis est arrivé."
        )
    if jour > base.aujourd_hui() + LIVRAISON_MAX:
        raise ValueError(f"Le {formater_date(saisie)} est dans plus d’un an. Vérifiez l’année.")
    return jour


def lire_etat_commande(actuelle: dict | None = None) -> tuple[str, str | None] | None:
    """Statut et date du formulaire, ou None avec un message si quelque chose ne va pas."""
    statut, saisie = request.form.get("statut"), request.form.get("date_estimee")
    if statut not in STATUTS:
        flash("Choisissez un statut.")
        return None
    # Une commande en retard peut garder sa date d'origine.
    if actuelle and saisie and saisie == actuelle["date_estimee"] and statut != "livrée":
        return statut, saisie
    try:
        prevue = lire_date_prevue(saisie, statut)
    except ValueError as erreur:
        flash(str(erreur))
        return None
    return statut, prevue.isoformat() if prevue else None


def enregistrer_commande() -> bool:
    nom = request.form.get("nom", "").strip()
    if not nom:
        flash("Indiquez le nom du client.")
        return False
    if not (etat := lire_etat_commande()) or not (courriel := lire_courriel()):
        return False
    if (adresse := lire_formulaire_livraison(obligatoire=False)) is None:
        return False
    # Un double clic ne doit pas créer deux commandes.
    if (envoi := request.form.get("envoi", "")) in envois_recus:
        return True
    envois_recus.append(envoi)
    verifier_adresse(adresse)
    commande = base.creer_commande(nom, courriel, *etat, livraison=adresse)
    envoi = envoyer_numero(commande, nom, courriel)
    flash(f"Commande {commande['numero']} créée. "
          f"{envoi or f'Un courriel est parti vers {courriel}.'}")
    if base.lire("SELECT 1 FROM employes WHERE courriel = ?", courriel):
        flash("Cette adresse est aussi celle d’un employé. Ses demandes iront à un collègue.")
    return True


def lire_formulaire_livraison(obligatoire: bool) -> dict | None:
    try:
        return livraison.lire_livraison(request.form, obligatoire)
    except ValueError as erreur:
        flash(str(erreur))
        return None


def verifier_adresse(adresse: dict, client: bool = False) -> bool:
    """Un client doit corriger une adresse inconnue. Le responsable est averti et décide.

    Une panne de Postes Canada n'empêche pas de commander : l'adresse reste « à vérifier ».
    """
    adresse["verifiee"] = 0
    if not adresse["adresse"]:
        return True
    choisie = session.get("adresse_choisie") or {}
    if choisie and all(
        postes.mots(choisie[c]) == postes.mots(adresse[c])
        for c in ("adresse", "ville", "code_postal")
    ):
        adresse["verifiee"] = 1
        return True
    try:
        adresse |= postes.verifier(adresse)
    except postes.AdresseInconnue as erreur:
        flash(str(erreur))
        return not client
    except postes.ERREURS as erreur:
        print(f"Adresse non vérifiée : {type(erreur).__name__} {erreur}", file=sys.stderr)
    return True


def enregistrer_achat(client: dict | None) -> bool:
    """Commande passée par le client lui-même."""
    nom = client["nom"] if client else request.form.get("nom", "").strip()[:80]
    if not nom:
        flash("Indiquez votre nom.")
        return False
    if not (courriel := client["courriel"] if client else lire_courriel()):
        return False
    if not (adresse := lire_formulaire_livraison(obligatoire=True)):
        return False
    if (envoi := request.form.get("envoi", "")) in envois_recus:
        return True
    envois_recus.append(envoi)
    if not verifier_adresse(adresse, client=True):
        envois_recus.remove(envoi)  # le formulaire corrigé doit pouvoir repartir
        return False
    # Un visiteur ne peut pas renommer le client à qui appartient déjà ce courriel.
    commande = base.creer_commande(
        nom, courriel, STATUTS[0], None, livraison=adresse, renommer=False
    )
    echec = envoyer_numero(commande, nom, courriel)
    if client:
        flash(f"Commande {commande['numero']} enregistrée.")
    elif echec:
        flash("Commande enregistrée, mais le courriel n’est pas parti. "
              "L’équipe vous donnera votre numéro.")
    else:
        # Afficher le numéro ici ouvrirait le dossier de quelqu'un d'autre à qui tape son courriel.
        flash(f"Commande enregistrée. Son numéro est parti vers {courriel}.")
    return True


def envoyer_numero(commande: dict, nom: str, courriel: str) -> str:
    """Renvoie une phrase d'explication si le client n'a pas reçu son numéro."""
    if not courriel_actif():
        return "Le client n’a pas reçu son numéro : l’envoi des courriels est désactivé."
    numero, details = commande["numero"], ""
    if commande.get("contenu"):
        details += f"\nContenu : {commande['contenu']}"
    if commande.get("adresse"):
        details += f"\nAdresse : {livraison.formater_adresse(commande)}"
    if commande["date_estimee"]:
        details += f"\nLivraison prévue le {formater_date(commande['date_estimee'])}."
    try:
        envoyer_courriel(
            courriel, f"Votre commande {numero}",
            f"Bonjour {nom},\n\nVotre commande est enregistrée. Son numéro est {numero}."
            f"{details}\n\nGardez ce numéro : avec cette adresse courriel, il vous permet de "
            f"suivre votre colis et de poser vos questions.\n\n{NOM_SERVICE}",
        )
    except OSError as erreur:
        print(f"Numéro non envoyé : {erreur}", file=sys.stderr)
        return "Le client n’a pas reçu son numéro : l’envoi a échoué."
    return ""


def site_ouvert() -> bool:
    with socket.socket() as essai:
        essai.settimeout(1)
        return essai.connect_ex(("127.0.0.1", PORT)) == 0


def remplacer_ancien_site() -> bool:
    """Arrête l'exemplaire déjà ouvert, sinon le navigateur afficherait une ancienne version."""
    if sys.platform != "win32":
        return False
    print("Un ancien site tourne encore : je le remplace...")
    # Seulement si le programme qui occupe le port est bien ce site.
    commande = (
        f"$p = Get-NetTCPConnection -LocalPort {PORT} -State Listen "
        "| Select-Object -First 1 -ExpandProperty OwningProcess; "
        "$c = (Get-CimInstance Win32_Process -Filter ('ProcessId=' + $p)).CommandLine; "
        "if ($c -match 'web\\.py') { Stop-Process -Id $p -Force }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", commande],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    for _ in range(20):
        if not site_ouvert():
            return True
        time.sleep(0.25)
    return False


def main() -> None:
    parseur = argparse.ArgumentParser(description="Site de suivi des commandes")
    parseur.add_argument("--sans-mcp", action="store_true", help="lit la base sans serveur MCP")
    options = parseur.parse_args()
    adresse = f"http://127.0.0.1:{PORT}"
    if site_ouvert() and not remplacer_ancien_site():
        sys.exit(
            "Un ancien site tourne encore, et je n'ai pas pu l'arrêter. "
            "Ferme les autres fenêtres noires, puis relance lancer.bat."
        )
    cle = lire_secret("GEMINI_API_KEY")
    if not cle:
        sys.exit("La clé Gemini manque : lance configurer.bat.")
    suivi.demarrer()
    threading.Timer(1, webbrowser.open, [adresse]).start()
    print(f"Site ouvert : {adresse}\nGarde cette fenêtre ouverte. Ctrl+C pour arrêter.")
    creer_site(cle, mcp=not options.sans_mcp).run(port=PORT)


if __name__ == "__main__":
    main()
