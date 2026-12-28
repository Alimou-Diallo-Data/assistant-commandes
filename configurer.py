"""Configuration à faire une seule fois : clé Gemini, courriels et mot de passe du responsable."""

import importlib
import importlib.util
import re
import smtplib
import subprocess
import sys
from getpass import getpass
from pathlib import Path

import coffre
import postes
from alertes import VARIABLES_COURRIEL, courriel_actif, envoyer_courriel
from coffre import effacer_secret, enregistrer_secret, lire_secret

LONGUEUR_MOT_DE_PASSE = 8
MENU = """
1. Enregistrer la clé Gemini
2. Activer l'envoi des courriels
3. Désactiver l'envoi des courriels
4. Choisir le mot de passe du responsable
5. Vérifier les adresses avec Postes Canada
Entrée pour quitter

Les employés et les clients se gèrent sur le site, avec l'accès du responsable."""


def enregistrer_cle_gemini() -> None:
    if cle := getpass("Colle ta clé Gemini (rien ne s'affiche) : ").strip():
        enregistrer_secret("GEMINI_API_KEY", cle)
        print("Clé enregistrée.")


def activer_courriels() -> None:
    adresse = input("Adresse Gmail qui enverra les alertes : ").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", adresse):
        print("Ce courriel n'a pas l'air valide.")
        return
    print("Code à créer sur https://myaccount.google.com/apppasswords")
    code = "".join(getpass("Colle le code de 16 lettres (rien ne s'affiche) : ").split())
    if not code:
        return
    valeurs = dict(zip(VARIABLES_COURRIEL, (adresse, code), strict=True))
    try:
        envoyer_courriel(
            adresse, "Essai de l'assistant de commandes", "L'envoi des alertes est activé.", valeurs
        )
    except smtplib.SMTPAuthenticationError:
        print("Google refuse ce code. Vient-il bien de ce compte ? Rien n'est enregistré.")
        return
    except OSError as erreur:
        print(f"Envoi impossible : {erreur}. Rien n'est enregistré.")
        return
    for nom, valeur in valeurs.items():
        enregistrer_secret(nom, valeur)
    print(f"C'est activé. Un courriel d'essai est parti vers {adresse}.")


def desactiver_courriels() -> None:
    for nom in VARIABLES_COURRIEL:
        effacer_secret(nom)
    print("Envoi désactivé. Tu peux aussi supprimer le code sur la page de Google.")


def choisir_mot_de_passe() -> None:
    from werkzeug.security import generate_password_hash

    mot_de_passe = getpass("Nouveau mot de passe (rien ne s'affiche) : ")
    if len(mot_de_passe) < LONGUEUR_MOT_DE_PASSE:
        print(f"Il faut au moins {LONGUEUR_MOT_DE_PASSE} caractères.")
    elif getpass("Écris-le encore une fois : ") != mot_de_passe:
        print("Les deux mots de passe sont différents. Rien n'est enregistré.")
    else:
        # Seule une empreinte est gardée : le mot de passe ne peut pas être relu.
        enregistrer_secret("MOT_DE_PASSE_PERSONNEL", generate_password_hash(mot_de_passe))
        print("Mot de passe enregistré.")


def activer_postes_canada() -> None:
    print("La clé se crée dans ton compte AdresseComplète, sur postescanada.ca/adressecomplete")
    cle = getpass("Colle la clé (rien ne s'affiche, « non » pour désactiver) : ").strip()
    if cle.lower() == "non":
        effacer_secret("POSTES_CANADA_CLE")
        print("Vérification désactivée.")
    elif cle:
        try:
            postes.appeler(
                postes.FIND, cle, SearchTerm="2701 Riverside", Country="CAN",
                LanguagePreference="fr",
            )
        except (OSError, RuntimeError, ValueError, KeyError) as erreur:
            print(f"La clé ne fonctionne pas : {erreur}. Rien n'est enregistré.")
            return
        enregistrer_secret("POSTES_CANADA_CLE", cle)
        print("C'est activé. Chaque adresse sera vérifiée avant de confirmer la commande.")


ACTIONS = {
    "1": enregistrer_cle_gemini, "2": activer_courriels,
    "3": desactiver_courriels, "4": choisir_mot_de_passe,
    "5": activer_postes_canada,
}


def installer_modules() -> None:
    """Installe les modules manquants, même si le programme est lancé depuis VS Code."""
    if coffre.keyring is not None and importlib.util.find_spec("flask"):
        return
    print("Première utilisation : installation des modules, patiente un peu...")
    modules = Path(__file__).with_name("requirements-mcp.txt")
    commande = [sys.executable, "-m", "pip", "install", "-q", "-r", str(modules)]
    if subprocess.run(commande).returncode:
        sys.exit("L'installation a échoué. Copie le message affiché plus haut.")
    importlib.invalidate_caches()
    importlib.reload(coffre)


def main() -> None:
    while True:
        print("\nClé Gemini :", "enregistrée" if lire_secret("GEMINI_API_KEY") else "manquante")
        print("Envoi des courriels :", "activé" if courriel_actif() else "désactivé (simulation)")
        defini = lire_secret("MOT_DE_PASSE_PERSONNEL")
        print("Mot de passe du responsable :", "défini" if defini else "manquant")
        postes_actif = lire_secret("POSTES_CANADA_CLE")
        print("Adresses vérifiées par Postes Canada :", "oui" if postes_actif else "non")
        print(MENU)
        choix = input("Ton choix : ").strip()
        if not choix:
            return
        if action := ACTIONS.get(choix):
            action()


if __name__ == "__main__":
    try:
        installer_modules()
        main()
    except (KeyboardInterrupt, EOFError):
        print()
