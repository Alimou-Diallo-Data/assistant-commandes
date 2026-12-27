"""Choisit un employé disponible et le prévient d'une demande à traiter."""

import base64
import json
import os
import re
import smtplib
import unicodedata
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from coffre import lire_secret

FICHIER_EMPLOYES = Path(__file__).with_name("employes.json")
FICHIER_EXEMPLE = Path(__file__).with_name("employes.exemple.json")
FICHIER_DEMANDES = Path(__file__).with_name("demandes.jsonl")
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
VARIABLES_TWILIO = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_NUMERO")
VARIABLES_COURRIEL = ("COURRIEL_EXPEDITEUR", "COURRIEL_MOT_DE_PASSE")
LONGUEUR_TEXTO = 136


def lire_demandes() -> list[dict]:
    if not FICHIER_DEMANDES.exists():
        return []
    lignes = FICHIER_DEMANDES.read_text(encoding="utf-8").splitlines()
    return [json.loads(ligne) for ligne in lignes]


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


def envoyer_courriel(destinataire: str, texte: str, acces: dict | None = None) -> None:
    acces = acces or {nom: lire_secret(nom) for nom in VARIABLES_COURRIEL}
    expediteur, mot_de_passe = (acces[nom] for nom in VARIABLES_COURRIEL)
    courriel = EmailMessage()
    courriel["From"], courriel["To"] = expediteur, destinataire
    courriel["Subject"] = texte.split(" : ")[0].replace(" a traiter", " à traiter")
    courriel.set_content(f"{texte}\n\nMessage automatique de l’assistant de commandes.")
    serveur = os.getenv("COURRIEL_SERVEUR", "smtp.gmail.com")
    with smtplib.SMTP_SSL(serveur, 465, timeout=30) as smtp:
        smtp.login(expediteur, "".join(mot_de_passe.split()))
        smtp.send_message(courriel)


def envoyer_notification(sujet: str, texte: str) -> None:
    donnees = {"topic": sujet, "title": "Demande client", "message": texte}
    requete = Request(
        "https://ntfy.sh/",
        data=json.dumps(donnees).encode(),
        headers={"Content-Type": "application/json"},
    )
    urlopen(requete, timeout=30).close()


def prevenir(employe: dict, texte: str) -> str:
    """Envoie l'alerte par le premier moyen configuré et décrit ce qui s'est passé."""
    try:
        if FICHIER_EMPLOYES.exists():
            if employe.get("telephone") and all(lire_secret(nom) for nom in VARIABLES_TWILIO):
                envoyer_texto(employe["telephone"], texte)
                return "texto accepté par Twilio"
            if all(lire_secret(nom) for nom in VARIABLES_COURRIEL):
                envoyer_courriel(employe["courriel"], texte)
                return "courriel envoyé"
            if employe.get("sujet_ntfy"):
                envoyer_notification(employe["sujet_ntfy"], texte)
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


def signaler_demande(motif: str, message: str, maintenant: datetime | None = None) -> dict:
    maintenant = maintenant or datetime.now()
    fichier = FICHIER_EMPLOYES if FICHIER_EMPLOYES.exists() else FICHIER_EXEMPLE
    employes = json.loads(fichier.read_text(encoding="utf-8-sig"))
    demandes = lire_demandes()
    employe = choisir_employe(employes, demandes, maintenant)
    numero = f"D{len(demandes) + 1:04}"
    texte = rediger_alerte(numero, motif)

    demande = {
        "numero": numero, "date": f"{maintenant:%Y-%m-%d %H:%M}",
        "motif": motif, "message": message, "texte": texte,
        "employe": employe["nom"] if employe else None,
        "courriel": employe["courriel"] if employe else None,
        "alerte": prevenir(employe, texte) if employe else "personne n'est disponible",
    }
    with FICHIER_DEMANDES.open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(demande, ensure_ascii=False) + "\n")
    return demande
