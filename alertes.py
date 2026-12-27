"""Choisit un employé disponible et le prévient d'une demande à traiter."""

import base64
import json
import os
import re
import secrets
import smtplib
import threading
import unicodedata
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from coffre import lire_secret
from registres import lire_liste

FICHIER_EMPLOYES = Path(__file__).with_name("employes.json")
FICHIER_EXEMPLE = Path(__file__).with_name("employes.exemple.json")
FICHIER_DEMANDES = Path(__file__).with_name("demandes.jsonl")
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
VARIABLES_TWILIO = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_NUMERO")
VARIABLES_COURRIEL = ("COURRIEL_EXPEDITEUR", "COURRIEL_MOT_DE_PASSE")
LONGUEUR_TEXTO = 136
# Demandes que l'employé tranche en répondant 1 ou 0 à son courriel.
DEMANDES_A_DECIDER = {"remboursement": "rembours", "annulation": "annul", "retour": "retour"}
VERROU = threading.RLock()


def lire_demandes() -> list[dict]:
    if not FICHIER_DEMANDES.exists():
        return []
    lignes = FICHIER_DEMANDES.read_text(encoding="utf-8").splitlines()
    return [json.loads(ligne) for ligne in lignes]


def modifier_demande(numero: str, **champs) -> None:
    with VERROU:
        demandes = [d | champs if d["numero"] == numero else d for d in lire_demandes()]
        copie = FICHIER_DEMANDES.with_suffix(".tmp")
        lignes = (json.dumps(d, ensure_ascii=False) + "\n" for d in demandes)
        copie.write_text("".join(lignes), encoding="utf-8")
        copie.replace(FICHIER_DEMANDES)


def trouver_type(texte: str) -> str | None:
    return next((nom for nom, mot in DEMANDES_A_DECIDER.items() if mot in texte.lower()), None)


def est_disponible(employe: dict, maintenant: datetime) -> bool:
    """Sans horaire indiqué, seule la case « disponible » compte."""
    return (
        employe["disponible"]
        and JOURS[maintenant.weekday()] in employe.get("jours", JOURS)
        and employe.get("debut", "00:00") <= f"{maintenant:%H:%M}" < employe.get("fin", "24:00")
    )


def choisir_employe(
    employes: list[dict], demandes: list[dict], maintenant: datetime
) -> dict | None:
    """Parmi les disponibles, prend celui qui a reçu le moins de demandes aujourd'hui."""
    aujourdhui = f"{maintenant:%Y-%m-%d}"
    recues = [d["courriel"] for d in demandes if d["date"].startswith(aujourdhui)]
    disponibles = [e for e in employes if est_disponible(e, maintenant)]
    return min(disponibles, key=lambda e: recues.count(e["courriel"]), default=None)


def rediger_alerte(numero: str, motif: str) -> str:
    """Un seul texto, sans lien ni accent : un accent peut doubler le prix de l'envoi."""
    motif = re.sub(r"\S*(?:://|www\.)\S*", "[lien retiré]", motif)
    texte = unicodedata.normalize("NFD", f"Demande {numero} a traiter : {motif}")
    texte = " ".join(texte.encode("ascii", "ignore").decode().split())
    return texte if len(texte) <= LONGUEUR_TEXTO else f"{texte[:LONGUEUR_TEXTO - 3]}..."


def envoyer_texto(telephone: str, texte: str) -> None:
    compte, jeton, expediteur = (lire_secret(nom) for nom in VARIABLES_TWILIO)
    identifiants = base64.b64encode(f"{compte}:{jeton}".encode()).decode()
    requete = Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{compte}/Messages.json",
        data=urlencode({"To": telephone, "From": expediteur, "Body": texte}).encode(),
        headers={"Authorization": f"Basic {identifiants}"},
    )
    # Pas de nouvel essai automatique : l'employé pourrait recevoir le texto en double.
    urlopen(requete, timeout=30).close()


def courriel_actif() -> bool:
    return FICHIER_EMPLOYES.exists() and all(lire_secret(nom) for nom in VARIABLES_COURRIEL)


def envoyer_courriel(
    destinataire: str, sujet: str, corps: str, acces: dict | None = None
) -> None:
    acces = acces or {nom: lire_secret(nom) for nom in VARIABLES_COURRIEL}
    expediteur, mot_de_passe = (acces[nom] for nom in VARIABLES_COURRIEL)
    courriel = EmailMessage()
    courriel["From"], courriel["To"], courriel["Subject"] = expediteur, destinataire, sujet
    courriel.set_content(corps)
    serveur = os.getenv("COURRIEL_SERVEUR", "smtp.gmail.com")
    with smtplib.SMTP_SSL(serveur, 465, timeout=30) as smtp:
        smtp.login(expediteur, "".join(mot_de_passe.split()))
        smtp.send_message(courriel)


def ecrire_a_l_employe(demande: dict) -> None:
    lignes = [
        f"Bonjour {demande['employe']},",
        "",
        f"Motif : {demande['motif']}",
        f"Message du client : {demande['message']}",
        f"Client : {demande['client'] or 'non enregistré'} {demande['courriel_client']}".strip(),
        f"Commande : {demande['commande'] or 'non précisée'}",
        "",
    ]
    if demande["type"]:
        lignes += [
            f"Type : {demande['type']}",
            "Pour décider, répondez à ce courriel avec un seul chiffre :",
            "1 = approuver",
            "0 = refuser",
            "Si le client est enregistré, il sera prévenu automatiquement.",
        ]
    else:
        lignes.append("Cette demande n'attend pas de décision : contactez directement le client.")
    sujet = f"Demande {demande['numero']} à traiter [{demande['jeton']}]"
    envoyer_courriel(demande["courriel"], sujet, "\n".join(lignes))


def rediger_lettre(demande: dict, texte: str) -> str:
    return f"Bonjour {demande['client']},\n\n{texte}\n\nLe service à la clientèle"


def accuser_reception(demande: dict) -> bool:
    """Prévient le client que sa demande est reçue. Aucun texte ne vient du modèle."""
    if not demande["courriel_client"] or not courriel_actif():
        return False
    suite = (
        "Elle est en cours de traitement par un employé."
        if demande["employe"] else "Un employé la traitera dès que possible."
    )
    texte = f"Nous avons bien reçu votre demande {demande['numero']} concernant la commande "
    texte += f"{demande['commande']}. {suite}"
    if demande["type"]:
        texte += "\nVous recevrez un courriel dès qu'une décision sera prise."
    try:
        envoyer_courriel(
            demande["courriel_client"],
            f"Votre demande {demande['numero']} est reçue",
            rediger_lettre(demande, texte),
        )
    except OSError:
        return False
    return True


def envoyer_notification(sujet: str, texte: str) -> None:
    donnees = {"topic": sujet, "title": "Demande client", "message": texte}
    requete = Request(
        "https://ntfy.sh/",
        data=json.dumps(donnees).encode(),
        headers={"Content-Type": "application/json"},
    )
    urlopen(requete, timeout=30).close()


def prevenir(demande: dict, employe: dict) -> str:
    """Envoie l'alerte par le premier moyen configuré et décrit ce qui s'est passé."""
    try:
        if courriel_actif():
            ecrire_a_l_employe(demande)
            return "courriel envoyé"
        if FICHIER_EMPLOYES.exists():
            if employe.get("telephone") and all(lire_secret(nom) for nom in VARIABLES_TWILIO):
                envoyer_texto(employe["telephone"], demande["texte"])
                return "texto accepté par Twilio"
            if employe.get("sujet_ntfy"):
                envoyer_notification(employe["sujet_ntfy"], demande["texte"])
                return "notification envoyée"
    except HTTPError as erreur:
        with erreur:
            try:
                code = json.load(erreur).get("code", "inconnu")
            except (OSError, ValueError, AttributeError):
                code = "inconnu"
        return f"échec de l'envoi (HTTP {erreur.code}, code {code})"
    except smtplib.SMTPAuthenticationError:
        return "échec de l'envoi (courriel ou mot de passe d'application refusé)"
    except OSError:  # couvre aussi les autres erreurs de smtplib
        return "échec de l'envoi (connexion impossible ou courriel refusé)"
    return "simulation, rien n'a été envoyé"


def signaler_demande(
    motif: str, message: str, client: dict | None = None, maintenant: datetime | None = None
) -> dict:
    maintenant = maintenant or datetime.now()
    fichier = FICHIER_EMPLOYES if FICHIER_EMPLOYES.exists() else FICHIER_EXEMPLE
    employes = lire_liste(fichier)
    client = client or {}
    with VERROU:
        demandes = lire_demandes()
        employe = choisir_employe(employes, demandes, maintenant)
        numero = f"D{len(demandes) + 1:04}"
        demande = {
            "numero": numero, "date": f"{maintenant:%Y-%m-%d %H:%M}",
            "type": trouver_type(f"{motif} {message}"), "motif": motif, "message": message,
            "texte": rediger_alerte(numero, motif), "client": client.get("nom", ""),
            "courriel_client": client.get("courriel", ""), "commande": client.get("commande", ""),
            "employe": employe["nom"] if employe else None,
            "courriel": employe["courriel"] if employe else None,
            # Prouve qu'une réponse vient bien de la personne qui a reçu la demande.
            "jeton": secrets.token_hex(6),
        }
        demande["alerte"] = (
            prevenir(demande, employe) if employe else "personne n'est disponible"
        )
        attend = demande["type"] and demande["alerte"] == "courriel envoyé"
        demande["etat"] = "en attente" if attend else "transférée"
        demande["client_prevenu"] = accuser_reception(demande)
        with FICHIER_DEMANDES.open("a", encoding="utf-8") as journal:
            journal.write(json.dumps(demande, ensure_ascii=False) + "\n")
    return demande
