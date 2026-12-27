"""Listes gardées sur l'ordinateur : employés et clients. Elles ne vont pas sur GitHub."""

import json
from pathlib import Path

FICHIER_CLIENTS = Path(__file__).with_name("clients.json")


def lire_liste(fichier: Path) -> list[dict]:
    if not fichier.exists():
        return []
    return json.loads(fichier.read_text(encoding="utf-8-sig"))


def enregistrer_liste(fichier: Path, elements: list[dict]) -> None:
    lignes = ",\n".join(f"  {json.dumps(e, ensure_ascii=False)}" for e in elements)
    fichier.write_text(f"[\n{lignes}\n]\n" if elements else "[]\n", encoding="utf-8")


def trouver_client(references: set[str]) -> dict | None:
    """Propriétaire des commandes citées, seulement s'il n'y en a qu'un."""
    trouves = [
        client | {"commande": reference}
        for client in lire_liste(FICHIER_CLIENTS)
        for reference in sorted(references) if reference in client["commandes"]
    ]
    return trouves[0] if len({c["courriel"] for c in trouves}) == 1 else None
