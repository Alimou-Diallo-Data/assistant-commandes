"""Lit les décisions des employés (1 ou 0) et prévient les clients."""

import html
import imaplib
import os
import re
import threading
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr

from alertes import (
    VARIABLES_COURRIEL,
    courriel_actif,
    envoyer_courriel,
    lire_demandes,
    modifier_demande,
    rediger_lettre,
)
from coffre import lire_secret

DECISIONS = {"1": "approuvée", "0": "refusée"}
SECONDES_ENTRE_LECTURES = 20


def extraire_choix(message: EmailMessage) -> str | None:
    """Seule la première ligne compte : la suite peut être une signature ou une citation."""
    partie = message.get_body(preferencelist=("plain", "html"))
    if partie is None:
        return None
    try:
        texte = partie.get_content()
    except LookupError:  # encodage inconnu
        return None
    if partie.get_content_type() == "text/html":
        texte = re.sub(r"(?i)<br\s*/?>|</(?:div|p)>", "\n", texte)
        texte = html.unescape(re.sub(r"<[^>]+>", "", texte))
    premiere = next((ligne.strip() for ligne in texte.splitlines() if ligne.strip()), "")
    trouve = re.fullmatch(r"([01])\s*[.!]?", premiere)
    return trouve[1] if trouve else None


def lire_reponses(boite: imaplib.IMAP4, demande: dict) -> list[str | None]:
    """Choix reçus pour cette demande ; None pour une réponse incompréhensible."""
    choix = []
    _, [numeros] = boite.search(None, "SUBJECT", f'"{demande["jeton"]}"')
    for numero in (numeros or b"").split():
        # PEEK : le courriel reste marqué comme non lu.
        _, contenu = boite.fetch(numero, "(BODY.PEEK[])")
        message = message_from_bytes(contenu[0][1], policy=policy.default)
        expediteur = parseaddr(str(message["From"]))[1].lower()
        if (
            message["In-Reply-To"]
            and expediteur == demande["courriel"].lower()
            and demande["jeton"] in str(message["Subject"])
        ):
            choix.append(extraire_choix(message))
    return choix


def enregistrer_decision(demande: dict, choix: list[str | None]) -> str | None:
    numero = demande["numero"]
    if decision := next((c for c in choix if c), None):
        etat = DECISIONS[decision]
        modifier_demande(numero, etat=etat, client_informe=False)
        return f"Demande {numero} ({demande['type']}) {etat} par {demande['employe']}."
    if choix and not demande.get("relance"):
        envoyer_courriel(
            demande["courriel"],
            f"Re: Demande {numero} à traiter [{demande['jeton']}]",
            "Réponse non comprise. Répondez seulement 1 pour approuver ou 0 pour refuser.",
        )
        modifier_demande(numero, relance=True)
        return f"Demande {numero} : réponse non comprise, l'employé est relancé."
    return None


def informer_client(demande: dict) -> str | None:
    if demande["courriel_client"]:
        envoyer_courriel(
            demande["courriel_client"],
            f"Votre demande {demande['numero']} est {demande['etat']}",
            rediger_lettre(
                demande,
                f"Votre demande {demande['numero']} ({demande['type']}, commande "
                f"{demande['commande']}) a été {demande['etat']}.",
            ),
        )
    modifier_demande(demande["numero"], client_informe=True)
    return f"Client informé : {demande['numero']}." if demande["courriel_client"] else None


def verifier_reponses() -> list[str]:
    nouvelles = []
    if en_attente := [d for d in lire_demandes() if d.get("etat") == "en attente"]:
        adresse, mot_de_passe = (lire_secret(nom) for nom in VARIABLES_COURRIEL)
        serveur = os.getenv("COURRIEL_SERVEUR_IMAP", "imap.gmail.com")
        with imaplib.IMAP4_SSL(serveur, timeout=30) as boite:
            boite.login(adresse, "".join(mot_de_passe.split()))
            boite.select("INBOX", readonly=True)
            for demande in en_attente:
                nouvelles.append(enregistrer_decision(demande, lire_reponses(boite, demande)))
    # Une décision dont l'envoi au client a échoué est renvoyée au passage suivant.
    for demande in lire_demandes():
        if demande.get("etat") in DECISIONS.values() and not demande["client_informe"]:
            nouvelles.append(informer_client(demande))
    return [n for n in nouvelles if n]


def surveiller(arret: threading.Event) -> None:
    en_panne = False
    while True:
        try:
            for nouvelle in verifier_reponses():
                print(f"\n[Suivi] {nouvelle}")
            en_panne = False
        except (OSError, imaplib.IMAP4.error) as erreur:
            if not en_panne:
                print(f"\n[Suivi] Lecture des réponses impossible, nouvel essai : {erreur}")
            en_panne = True
        if arret.wait(SECONDES_ENTRE_LECTURES):
            return


def demarrer() -> threading.Event | None:
    """Surveille les réponses en arrière-plan si l'envoi des courriels est activé."""
    if not courriel_actif():
        return None
    arret = threading.Event()
    threading.Thread(target=surveiller, args=(arret,), daemon=True).start()
    return arret
