"""Choisit un employé disponible et le prévient d'une demande à traiter."""

import base64
import json
import os
import re
import secrets
import smtplib
import unicodedata
from datetime import datetime
from email.message import EmailMessage
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import base
from coffre import lire_secret

JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
VARIABLES_TWILIO = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_NUMERO")
VARIABLES_COURRIEL = ("COURRIEL_EXPEDITEUR", "COURRIEL_MOT_DE_PASSE")
LONGUEUR_TEXTO = 136
# Demandes que l'employé tranche en répondant 1 ou 0 à son courriel.
DEMANDES_A_DECIDER = {"remboursement": "rembours", "annulation": "annul", "retour": "retour"}


def trouver_type(texte: str) -> str:
    return next((nom for nom, mot in DEMANDES_A_DECIDER.items() if mot in texte.lower()), "")


def est_disponible(employe: dict, maintenant: datetime) -> bool:
    """Sans jours indiqués, l'employé travaille tous les jours."""
    return bool(
        employe["disponible"]
        and JOURS[maintenant.weekday()] in (employe["jours"] or ",".join(JOURS)).split(",")
        and employe["debut"] <= f"{maintenant:%H:%M}" < employe["fin"]
    )


def choisir_employe(maintenant: datetime, sauf: str = "") -> dict | None:
    """Parmi les disponibles, prend celui qui a reçu le moins de demandes aujourd'hui.

    « sauf » : adresses à écarter, dont celle du client. Personne ne juge sa propre demande.
    """
    employes = base.lire(
        "SELECT *, (SELECT COUNT(*) FROM demandes WHERE demandes.courriel = employes.courriel "
        "AND date LIKE ?) AS recues FROM employes ORDER BY recues, id", f"{maintenant:%Y-%m-%d}%"
    )
    ecartes = sauf.lower().split(",")
    return next((
        e for e in employes
        if est_disponible(e, maintenant) and e["courriel"].lower() not in ecartes
    ), None)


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
    return all(lire_secret(nom) for nom in VARIABLES_COURRIEL)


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
            "Pour décider, utilisez l'espace employé ou répondez à ce courriel avec un chiffre :",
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
        texte = rediger_alerte(demande["numero"], demande["motif"])
        if employe["telephone"] and all(lire_secret(nom) for nom in VARIABLES_TWILIO):
            envoyer_texto(employe["telephone"], texte)
            return "texto accepté par Twilio"
        if employe["sujet_ntfy"]:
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


def confier(demande: dict, employe: dict, maintenant: datetime) -> dict:
    """Confie la demande à un employé et le prévient. L'ancien code cesse d'être valable."""
    contactes = [c for c in (demande["contactes"], employe["courriel"]) if c]
    champs = {
        "employe": employe["nom"], "courriel": employe["courriel"],
        # Prouve qu'une réponse vient bien de la personne qui a reçu la demande.
        "jeton": secrets.token_hex(6),
        "contactes": ",".join(contactes), "confiee_le": f"{maintenant:%Y-%m-%d %H:%M}",
        "etat": "en attente" if demande["type"] else "transférée", "relance": 0,
    }
    if not base.modifier_demande(
        demande["id"], si="etat IN ('en attente', 'transférée')", **champs
    ):
        return demande
    demande = demande | champs
    demande["alerte"] = prevenir(demande, employe)
    base.modifier_demande(demande["id"], alerte=demande["alerte"])
    return demande


def signaler_demande(
    motif: str, message: str, client: dict | None = None, maintenant: datetime | None = None
) -> dict:
    maintenant = maintenant or datetime.now()
    client = client or {}
    # Enregistrée avant tout envoi : une panne ne peut pas la faire disparaître.
    identifiant = base.ajouter(
        "demandes", date=f"{maintenant:%Y-%m-%d %H:%M}",
        type=trouver_type(f"{motif} {message}"), motif=motif, message=message,
        client=client.get("nom", ""), courriel_client=client.get("courriel", ""),
        commande=client.get("commande", ""), alerte="personne n'est disponible",
        confiee_le=f"{maintenant:%Y-%m-%d %H:%M}",
    )
    [demande] = base.lire_demandes("id = ?", identifiant)
    if employe := choisir_employe(maintenant, sauf=demande["courriel_client"]):
        demande = confier(demande, employe, maintenant)
    elif demande["type"]:
        base.modifier_demande(identifiant, etat="en attente")
        demande["etat"] = "en attente"
    demande["client_prevenu"] = accuser_reception(demande)
    return demande
