"""Base SQLite : employés, clients, commandes et demandes. Elle ne va pas sur GitHub."""

import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

DOSSIER = Path(__file__).parent
FICHIER_BASE = Path(os.getenv("ASSISTANT_BASE", DOSSIER / "assistant.db"))
TABLES = (
    """CREATE TABLE employes (
        id INTEGER PRIMARY KEY, nom TEXT NOT NULL,
        courriel TEXT NOT NULL UNIQUE COLLATE NOCASE,
        telephone TEXT NOT NULL DEFAULT '', sujet_ntfy TEXT NOT NULL DEFAULT '',
        disponible INTEGER NOT NULL DEFAULT 1, jours TEXT NOT NULL DEFAULT '',
        debut TEXT NOT NULL DEFAULT '00:00', fin TEXT NOT NULL DEFAULT '24:00')""",
    """CREATE TABLE clients (
        id INTEGER PRIMARY KEY, nom TEXT NOT NULL,
        courriel TEXT NOT NULL UNIQUE COLLATE NOCASE)""",
    """CREATE TABLE commandes (
        numero TEXT PRIMARY KEY, statut TEXT NOT NULL, date_estimee TEXT,
        client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL)""",
    """CREATE TABLE demandes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL,
        type TEXT NOT NULL DEFAULT '', motif TEXT NOT NULL, message TEXT NOT NULL,
        client TEXT NOT NULL DEFAULT '', courriel_client TEXT NOT NULL DEFAULT '',
        commande TEXT NOT NULL DEFAULT '', employe TEXT NOT NULL DEFAULT '',
        courriel TEXT NOT NULL DEFAULT '', jeton TEXT NOT NULL DEFAULT '',
        contactes TEXT NOT NULL DEFAULT '', confiee_le TEXT NOT NULL DEFAULT '',
        alerte TEXT NOT NULL DEFAULT '', etat TEXT NOT NULL DEFAULT 'transférée',
        client_informe INTEGER NOT NULL DEFAULT 1, relance INTEGER NOT NULL DEFAULT 0)""",
)
CHAMPS_LIVRAISON = (
    "contenu", "adresse", "appartement", "boite_postale", "ville", "province", "code_postal",
)
# Changements apportés depuis la première version de la base, dans l'ordre.
MISES_A_JOUR = (
    ("ALTER TABLE employes ADD COLUMN mot_de_passe TEXT NOT NULL DEFAULT ''",
     # Rempli tant que l'employé n'a pas remplacé son code d'accès temporaire.
     "ALTER TABLE employes ADD COLUMN code_expire TEXT NOT NULL DEFAULT ''",
     "ALTER TABLE demandes ADD COLUMN decidee_par TEXT NOT NULL DEFAULT ''"),
    ("""CREATE TABLE evenements (
        id INTEGER PRIMARY KEY, commande TEXT NOT NULL, date TEXT NOT NULL,
        statut TEXT NOT NULL, date_estimee TEXT)""",),
    ("ALTER TABLE commandes ADD COLUMN creee_le TEXT NOT NULL DEFAULT ''",
     # Garde le compte des clients juste, même après la suppression d'une fiche.
     "ALTER TABLE commandes ADD COLUMN acheteur INTEGER",
     "UPDATE commandes SET acheteur = client_id",
     # Seuls les numéros automatiques (C et six chiffres) ont une vraie date de création.
     """UPDATE commandes SET creee_le = COALESCE(
        (SELECT MIN(date) FROM evenements WHERE commande = numero), '')
        WHERE length(numero) = 7"""),
    (*(f"ALTER TABLE commandes ADD COLUMN {champ} TEXT NOT NULL DEFAULT ''"
       for champ in (*CHAMPS_LIVRAISON, "position", "position_le")),),
    ("ALTER TABLE commandes ADD COLUMN verifiee INTEGER NOT NULL DEFAULT 0",),
)
VERSION = 1 + len(MISES_A_JOUR)


@contextmanager
def connexion() -> Iterator[sqlite3.Connection]:
    lien = sqlite3.connect(FICHIER_BASE, timeout=10)
    lien.row_factory = sqlite3.Row
    try:
        lien.execute("PRAGMA foreign_keys = ON")
        if lire_version(lien) < VERSION:
            preparer(lien)
        with lien:
            yield lien
    finally:
        lien.close()


def lire_version(lien: sqlite3.Connection) -> int:
    return lien.execute("PRAGMA user_version").fetchone()[0]


def preparer(lien: sqlite3.Connection) -> None:
    """Crée la base ou la met à jour, tout ou rien."""
    lien.execute("BEGIN IMMEDIATE")
    with lien:
        # Relue ici : un autre programme a pu s'en charger entre-temps.
        version = lire_version(lien)
        if not version:
            for table in TABLES:
                lien.execute(table)
            importer_fichiers(lien)
        for etape in MISES_A_JOUR[max(version - 1, 0):]:
            for commande in etape:
                lien.execute(commande)
        lien.execute(f"PRAGMA user_version = {VERSION}")


def importer_fichiers(lien: sqlite3.Connection) -> None:
    """Reprend les commandes de démonstration et les données des anciennes versions."""
    def lire(nom: str, vide):
        fichier = DOSSIER / nom
        return json.loads(fichier.read_text(encoding="utf-8-sig")) if fichier.exists() else vide

    def inserer(table: str, valeurs: dict) -> int:
        return lien.execute(*requete_insertion(table, valeurs, "OR IGNORE")).lastrowid

    for numero, commande in lire("commandes.json", {}).items():
        inserer("commandes", {"numero": numero, **commande})
    for employe in lire("employes.json", []):
        employe["jours"] = ",".join(employe.get("jours", []))
        inserer("employes", employe)
    for client in lire("clients.json", []):
        numeros = client.pop("commandes")
        identifiant = inserer("clients", client)
        for numero in numeros:
            lien.execute(
                "UPDATE commandes SET client_id = ? WHERE numero = ?", (identifiant, numero)
            )
    journal = DOSSIER / "demandes.jsonl"
    if journal.exists():
        colonnes = {c["name"] for c in lien.execute("PRAGMA table_info(demandes)")} - {"id"}
        for ligne in journal.read_text(encoding="utf-8").splitlines():
            demande = json.loads(ligne)
            valeurs = {c: v for c, v in demande.items() if c in colonnes and v is not None}
            valeurs |= {"contactes": demande.get("courriel") or "", "confiee_le": demande["date"]}
            inserer("demandes", {"id": int(demande["numero"][1:]), **valeurs})


def requete_insertion(table: str, valeurs: dict, option: str = "") -> tuple[str, tuple]:
    # Les noms de tables et de colonnes viennent du code, jamais d'un utilisateur.
    marques = ", ".join("?" * len(valeurs))
    return (
        f"INSERT {option} INTO {table} ({', '.join(valeurs)}) VALUES ({marques})",
        tuple(valeurs.values()),
    )


def lire(sql: str, *valeurs) -> list[dict]:
    with connexion() as lien:
        return [dict(ligne) for ligne in lien.execute(sql, valeurs)]


def modifier(sql: str, *valeurs) -> int:
    """Renvoie le nombre de lignes changées."""
    with connexion() as lien:
        return lien.execute(sql, valeurs).rowcount


def ajouter(table: str, **valeurs) -> int:
    with connexion() as lien:
        return lien.execute(*requete_insertion(table, valeurs)).lastrowid


def aujourd_hui() -> date:
    return date.today()


def en_retard(commande: dict) -> bool:
    """La date prévue est passée et la commande n'est toujours pas livrée."""
    prevue = commande["date_estimee"]
    return bool(
        prevue and commande["statut"] != "livrée"
        and date.fromisoformat(prevue) < aujourd_hui()
    )


def charger_commandes() -> dict[str, dict]:
    lignes = lire("SELECT numero, statut, date_estimee FROM commandes ORDER BY numero")
    return {ligne.pop("numero"): ligne for ligne in lignes}


def trouver_client(references: set[str]) -> dict | None:
    """Propriétaire des commandes citées, seulement s'il n'y en a qu'un."""
    marques = ", ".join("?" * len(references))
    trouves = lire(
        "SELECT clients.*, commandes.numero AS commande FROM clients "
        f"JOIN commandes ON client_id = clients.id WHERE numero IN ({marques}) ORDER BY numero",
        *references,
    )
    return trouves[0] if len({c["id"] for c in trouves}) == 1 else None


def creer_commande(
    nom: str, courriel: str, statut: str, prevue: str | None,
    livraison: dict | None = None, renommer: bool = True,
) -> dict:
    """Crée la commande et le client au besoin. Le numéro est tiré au hasard, sans doublon."""
    livraison = livraison or {}
    conflit = "UPDATE SET nom = excluded.nom" if renommer else "NOTHING"
    with connexion() as lien:
        lien.execute(
            "INSERT INTO clients (nom, courriel) VALUES (?, ?) "
            f"ON CONFLICT (courriel) DO {conflit}", (nom, courriel)
        )
        cree = False
        while not cree:
            numero = f"C{secrets.randbelow(900_000) + 100_000}"
            cree = lien.execute(
                "INSERT OR IGNORE INTO commandes "
                "(numero, statut, date_estimee, creee_le, client_id, acheteur) "
                "SELECT ?, ?, ?, ?, id, id FROM clients WHERE courriel = ?",
                (numero, statut, prevue, f"{datetime.now():%Y-%m-%d %H:%M}", courriel),
            ).rowcount == 1
        noter_evenement(lien, numero, statut, prevue)
    if livraison:
        changer_livraison(numero, livraison)
    return {"numero": numero, "statut": statut, "date_estimee": prevue, **livraison}


def changer_livraison(numero: str, livraison: dict) -> None:
    colonnes = ", ".join(f"{champ} = ?" for champ in livraison)
    modifier(f"UPDATE commandes SET {colonnes} WHERE numero = ?", *livraison.values(), numero)


def situer_colis(numero: str, position: str) -> bool:
    """Seul un colis en route a une position."""
    return modifier(
        "UPDATE commandes SET position = ?, position_le = ? "
        "WHERE numero = ? AND statut = 'expédiée'",
        position, f"{datetime.now():%Y-%m-%d %H:%M}", numero,
    ) == 1


def supprimer_client(identifiant: int) -> None:
    """Efface aussi les adresses. Les commandes restent, pour les statistiques."""
    vides = ", ".join(f"{champ} = ''" for champ in (*CHAMPS_LIVRAISON, "position", "position_le"))
    with connexion() as lien:
        lien.execute(f"UPDATE commandes SET {vides} WHERE client_id = ?", (identifiant,))
        lien.execute("DELETE FROM clients WHERE id = ?", (identifiant,))


def changer_commande(numero: str, statut: str, prevue: str | None) -> bool:
    """Renvoie False si rien n'a changé."""
    with connexion() as lien:
        change = lien.execute(
            "UPDATE commandes SET statut = ?, date_estimee = ? "
            "WHERE numero = ? AND (statut, date_estimee) IS NOT (?, ?)",
            (statut, prevue, numero, statut, prevue),
        ).rowcount == 1
        if change:
            if statut != "expédiée":
                lien.execute(
                    "UPDATE commandes SET position = '', position_le = '' WHERE numero = ?",
                    (numero,),
                )
            noter_evenement(lien, numero, statut, prevue)
    return change


def noter_evenement(
    lien: sqlite3.Connection, numero: str, statut: str, prevue: str | None
) -> None:
    lien.execute(*requete_insertion("evenements", {
        "commande": numero, "date": f"{datetime.now():%Y-%m-%d %H:%M}",
        "statut": statut, "date_estimee": prevue,
    }))


def commandes_du_client(client_id: int) -> list[dict]:
    """Chaque commande avec ses changements, du plus récent au plus ancien."""
    commandes = lire("SELECT * FROM commandes WHERE client_id = ? ORDER BY numero", client_id)
    for commande in commandes:
        commande["en_retard"] = en_retard(commande)
        commande["evenements"] = lire(
            "SELECT * FROM evenements WHERE commande = ? ORDER BY id DESC", commande["numero"]
        )
    return commandes


def demandes_du_client(client: dict) -> list[dict]:
    return lire_demandes("lower(courriel_client) = lower(?)", client["courriel"])[::-1]


def lire_demandes(condition: str = "1", *valeurs) -> list[dict]:
    return lire(
        f"SELECT *, printf('D%04d', id) AS numero FROM demandes WHERE {condition} ORDER BY id",
        *valeurs,
    )


def modifier_demande(identifiant: int, si: str = "1", **champs) -> bool:
    """Avec « si », le changement n'a lieu que si la condition est encore vraie."""
    colonnes = ", ".join(f"{champ} = ?" for champ in champs)
    return modifier(
        f"UPDATE demandes SET {colonnes} WHERE id = ? AND {si}", *champs.values(), identifiant
    ) == 1
