"""Lit et enregistre les clés dans le gestionnaire d'identification de Windows."""

import os

try:
    import keyring
    from keyring.errors import KeyringError
except ModuleNotFoundError:
    keyring = None
    KeyringError = OSError

SERVICE = "assistant-commandes"


def lire_secret(nom: str) -> str:
    """Une variable d'environnement passe avant la valeur enregistrée."""
    if valeur := os.getenv(nom):
        return valeur
    if keyring is None:
        return ""
    try:
        return keyring.get_password(SERVICE, nom) or ""
    except KeyringError:
        return ""


def enregistrer_secret(nom: str, valeur: str) -> None:
    if keyring is None:
        raise RuntimeError("module keyring absent, lance configurer.bat")
    keyring.set_password(SERVICE, nom, valeur)


def effacer_secret(nom: str) -> None:
    if keyring is not None and keyring.get_password(SERVICE, nom):
        keyring.delete_password(SERVICE, nom)
