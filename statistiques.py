"""Chiffres pour le responsable : commandes, clients et demandes sur une période."""

from datetime import date, timedelta

import base
from main import MOIS, formater_date

MOIS_COURTS = (
    "janv.", "févr.", "mars", "avr.", "mai", "juin",
    "juill.", "août", "sept.", "oct.", "nov.", "déc.",
)
ETATS = {
    "préparation": ("En préparation", "statut = 'en préparation'"),
    "route": ("En cours de livraison", "statut = 'expédiée'"),
    "livrées": ("Livrées", "statut = 'livrée'"),
    "retard": ("Dont en retard", "statut != 'livrée' AND date_estimee < ?"),
}
# Date à laquelle chaque commande a atteint un statut. Une livraison annulée ne compte pas.
EXPEDITIONS = """SELECT commande, MIN(date) AS date FROM evenements
    WHERE statut = 'expédiée' GROUP BY commande"""
LIVRAISONS = """SELECT commande, MAX(evenements.date) AS date FROM evenements
    JOIN commandes ON numero = commande AND commandes.statut = 'livrée'
    WHERE evenements.statut = 'livrée' GROUP BY commande"""


def trouver_periode(genre: str, jour: date) -> tuple[date, date, str]:
    """Début, fin exclue et nom de la période qui contient ce jour."""
    if genre == "jour":
        return jour, jour + timedelta(days=1), f"le {formater_date(jour.isoformat())}"
    if genre == "annee":
        return date(jour.year, 1, 1), date(jour.year + 1, 1, 1), f"en {jour.year}"
    debut = jour.replace(day=1)
    return debut, mois_suivant(debut), f"en {MOIS[jour.month - 1]} {jour.year}"


def mois_suivant(jour: date) -> date:
    return (jour.replace(day=1) + timedelta(days=32)).replace(day=1)


def compter(debut: date, fin: date) -> dict[str, int]:
    bornes = (debut.isoformat(), fin.isoformat())
    [totaux] = base.lire(
        f"""SELECT
        (SELECT COUNT(*) FROM commandes WHERE creee_le >= ?1 AND creee_le < ?2) AS creees,
        (SELECT COUNT(DISTINCT acheteur) FROM commandes
            WHERE creee_le >= ?1 AND creee_le < ?2) AS clients,
        (SELECT COUNT(*) FROM ({EXPEDITIONS}) WHERE date >= ?1 AND date < ?2) AS expediees,
        (SELECT COUNT(*) FROM ({LIVRAISONS}) WHERE date >= ?1 AND date < ?2) AS livrees,
        (SELECT COUNT(*) FROM demandes WHERE date >= ?1 AND date < ?2) AS demandes""", *bornes
    )
    return totaux


def detailler(genre: str, debut: date, fin: date) -> list[dict]:
    """Une ligne par jour pour un mois, une ligne par mois pour une année."""
    lignes, jour = [], debut
    while genre != "jour" and jour < fin:
        if genre == "mois":
            suivant, court = jour + timedelta(days=1), str(jour.day)
            nom = f"{jour.day} {MOIS[jour.month - 1]}"
        else:
            suivant, nom = mois_suivant(jour), MOIS[jour.month - 1].capitalize()
            court = MOIS_COURTS[jour.month - 1]
        lignes.append({"jour": jour, "nom": nom, "court": court, **compter(jour, suivant)})
        jour = suivant
    return lignes


def compter_par_client(debut: date, fin: date) -> list[dict]:
    return base.lire(
        """SELECT clients.id, COALESCE(nom, 'Sans fiche client') AS nom, COUNT(*) AS commandes,
        SUM(statut = 'en préparation') AS preparation, SUM(statut = 'expédiée') AS route,
        SUM(statut = 'livrée') AS livrees
        FROM commandes LEFT JOIN clients ON clients.id = client_id
        WHERE creee_le >= ? AND creee_le < ?
        GROUP BY acheteur ORDER BY commandes DESC, nom""", debut.isoformat(), fin.isoformat()
    )


def compter_etats() -> list[dict]:
    return [
        {"cle": cle, "nom": nom, "total": len(lister(cle))} for cle, (nom, _) in ETATS.items()
    ]


def lister(etat: str = "", debut: date | None = None, fin: date | None = None) -> list[dict]:
    """Commandes d'un état, ou créées pendant une période."""
    condition = ETATS[etat][1] if etat else "creee_le >= ? AND creee_le < ?"
    valeurs = [base.aujourd_hui().isoformat()] if etat == "retard" else []
    if not etat:
        valeurs = [debut.isoformat(), fin.isoformat()]
    return base.lire(
        "SELECT commandes.*, COALESCE(nom, 'Sans fiche client') AS nom FROM commandes "
        f"LEFT JOIN clients ON clients.id = client_id WHERE {condition} "
        "ORDER BY creee_le DESC, numero DESC", *valeurs
    )
