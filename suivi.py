"""Suit les demandes : décisions par courriel, relais entre employés, réponse au client."""

import html
import imaplib
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr

import base
from alertes import (
    VARIABLES_COURRIEL,
    choisir_employe,
    confier,
    courriel_actif,
    envoyer_courriel,
    rediger_lettre,
)
from coffre import lire_secret

DECISIONS = {"1": "approuvée", "0": "refusée"}
SECONDES_ENTRE_LECTURES = 20
# L'employé chargé de la demande est aussi le client.
JUGE_ET_PARTIE = "(courriel != '' AND lower(courriel) = lower(courriel_client))"
DELAI_RELAIS = timedelta(minutes=int(os.getenv("DELAI_RELAIS_MINUTES", "15")))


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


def decider(demande: dict, choix: str, par: str) -> bool:
    """La première décision est définitive, qu'elle vienne du site ou d'un courriel."""
    return base.modifier_demande(
        demande["id"], si="etat = 'en attente'", etat=DECISIONS[choix], client_informe=0,
        decidee_par=par,
    )


def traiter_reponses(demande: dict, reponses: list[str | None]) -> str | None:
    numero = demande["numero"]
    if choix := next((r for r in reponses if r), None):
        if decider(demande, choix, demande["employe"]):
            return f"Demande {numero} {DECISIONS[choix]} par {demande['employe']}."
    elif reponses and base.modifier_demande(demande["id"], si="relance = 0", relance=1):
        envoyer_courriel(
            demande["courriel"],
            f"Re: Demande {numero} à traiter [{demande['jeton']}]",
            "Réponse non comprise. Répondez seulement 1 pour approuver ou 0 pour refuser.",
        )
        return f"Demande {numero} : réponse non comprise, l'employé est relancé."
    return None


def lire_decisions() -> list[str | None]:
    en_attente = base.lire_demandes(f"etat = 'en attente' AND jeton != '' AND NOT {JUGE_ET_PARTIE}")
    if not en_attente:
        return []
    adresse, mot_de_passe = (lire_secret(nom) for nom in VARIABLES_COURRIEL)
    serveur = os.getenv("COURRIEL_SERVEUR_IMAP", "imap.gmail.com")
    with imaplib.IMAP4_SSL(serveur, timeout=30) as boite:
        boite.login(adresse, "".join(mot_de_passe.split()))
        boite.select("INBOX", readonly=True)
        return [traiter_reponses(d, lire_reponses(boite, d)) for d in en_attente]


def relayer(maintenant: datetime) -> list[str]:
    """Passe à un autre employé les demandes restées sans décision."""
    limite = f"{maintenant - DELAI_RELAIS:%Y-%m-%d %H:%M}"
    nouvelles = []
    for demande in base.lire_demandes(
        f"(etat = 'en attente' AND (confiee_le <= ? OR {JUGE_ET_PARTIE})) "
        "OR (employe = '' AND etat IN ('en attente', 'transférée'))", limite
    ):
        sauf = f"{demande['contactes']},{demande['courriel_client']}"
        employe = choisir_employe(maintenant, sauf)
        if employe is None:
            continue
        suite = confier(demande, employe, maintenant)
        if suite["jeton"] == demande["jeton"]:
            continue  # décidée entre-temps
        nouvelles.append(f"Demande {demande['numero']} confiée à {employe['nom']}.")
        conflit = demande["courriel"].lower() == demande["courriel_client"].lower()
        if demande["courriel"] and courriel_actif() and not conflit:
            envoyer_courriel(
                demande["courriel"], f"Demande {demande['numero']} reprise",
                f"Bonjour {demande['employe']},\n\nSans réponse de votre part, la demande "
                f"{demande['numero']} a été confiée à {employe['nom']}. "
                "Vous n'avez plus rien à faire.",
            )
    return nouvelles


def informer_clients() -> list[str]:
    """Un envoi qui échoue est retenté au passage suivant."""
    nouvelles = []
    for demande in base.lire_demandes("etat IN ('approuvée', 'refusée') AND client_informe = 0"):
        if not demande["courriel_client"]:
            base.modifier_demande(demande["id"], client_informe=1)
        # Réservé avant l'envoi : deux programmes ouverts n'écrivent pas deux fois au client.
        elif base.modifier_demande(demande["id"], si="client_informe = 0", client_informe=1):
            try:
                envoyer_courriel(
                    demande["courriel_client"],
                    f"Votre demande {demande['numero']} est {demande['etat']}",
                    rediger_lettre(
                        demande,
                        f"Votre demande {demande['numero']} ({demande['type']}, commande "
                        f"{demande['commande']}) a été {demande['etat']}.",
                    ),
                )
            except OSError:
                base.modifier_demande(demande["id"], client_informe=0)
                raise
            nouvelles.append(f"Client informé : {demande['numero']}.")
    return nouvelles


def faire_le_suivi(maintenant: datetime | None = None) -> list[str]:
    nouvelles = lire_decisions() if courriel_actif() else []
    nouvelles += relayer(maintenant or datetime.now())
    if courriel_actif():
        nouvelles += informer_clients()
    return [n for n in nouvelles if n]


def surveiller(arret: threading.Event) -> None:
    en_panne = False
    while True:
        try:
            for nouvelle in faire_le_suivi():
                print(f"\n[Suivi] {nouvelle}")
            en_panne = False
        except (OSError, imaplib.IMAP4.error, sqlite3.Error) as erreur:
            if not en_panne:
                print(f"\n[Suivi] Suivi interrompu, nouvel essai : {erreur}")
            en_panne = True
        if arret.wait(SECONDES_ENTRE_LECTURES):
            return


def demarrer() -> threading.Event:
    arret = threading.Event()
    threading.Thread(target=surveiller, args=(arret,), daemon=True).start()
    return arret
