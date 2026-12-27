"""Configuration à faire une seule fois : employés, clients, clé Gemini et envoi des alertes."""

import importlib
import json
import re
import smtplib
import subprocess
import sys
from datetime import date
from difflib import get_close_matches
from getpass import getpass
from pathlib import Path

import coffre
from alertes import FICHIER_EMPLOYES, VARIABLES_COURRIEL, envoyer_courriel
from coffre import effacer_secret, enregistrer_secret, lire_secret
from main import FICHIER_COMMANDES, charger_commandes, extraire_references
from registres import FICHIER_CLIENTS, enregistrer_liste, lire_liste

STATUTS = ("en préparation", "expédiée", "livrée")
DOMAINES = (
    "gmail.com", "hotmail.com", "hotmail.ca", "outlook.com", "live.ca", "yahoo.com", "yahoo.ca",
    "yahoo.fr", "icloud.com", "videotron.ca", "bell.net", "sympatico.ca",
)

MENU = """
1. Ajouter un employé
2. Changer la disponibilité d'un employé
3. Supprimer un employé
4. Enregistrer la clé Gemini
5. Activer l'envoi des courriels
6. Désactiver l'envoi des courriels
7. Ajouter un client
8. Supprimer un client
Entrée pour quitter"""


def normaliser_telephone(saisie: str) -> str:
    chiffres = re.sub(r"\D", "", saisie)
    if len(chiffres) == 10:
        chiffres = f"1{chiffres}"
    return f"+{chiffres}" if chiffres else ""


def corriger_domaine(courriel: str) -> str:
    """Repère les fautes de frappe courantes, comme gamil.com."""
    nom, domaine = courriel.rsplit("@", 1)
    proches = get_close_matches(domaine.lower(), DOMAINES, n=1, cutoff=0.8)
    if domaine.lower() in DOMAINES or not proches:
        return courriel
    propose = f"{nom}@{proches[0]}"
    reponse = input(f"Voulais-tu dire {propose} ? (o/n) : ").strip().lower()
    return propose if reponse.startswith("o") else courriel


def demander_courriel(invite: str) -> str:
    while saisie := input(invite).strip():
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", saisie):
            return corriger_domaine(saisie)
        print("Ce courriel n'a pas l'air valide.")
    return ""


def afficher_employes(employes: list[dict]) -> None:
    print("\nEmployés :" if employes else "\nAucun employé enregistré.")
    for rang, employe in enumerate(employes, 1):
        etat = "disponible" if employe["disponible"] else "non disponible"
        horaire = f", {employe['debut']} à {employe['fin']}" if "debut" in employe else ""
        print(f"  {rang}. {employe['nom']} ({employe['courriel']}) : {etat}{horaire}")


def afficher_clients(clients: list[dict]) -> None:
    print("Clients :" if clients else "Aucun client enregistré.")
    for rang, client in enumerate(clients, 1):
        numeros = ", ".join(client["commandes"])
        print(f"  {rang}. {client['nom']} ({client['courriel']}) : {numeros}")


def choisir(elements: list[dict]) -> dict | None:
    saisie = input("Numéro dans la liste : ").strip()
    if saisie.isdecimal() and 1 <= int(saisie) <= len(elements):
        return elements[int(saisie) - 1]
    print("Rien à ce numéro.")
    return None


def ajouter_employe() -> None:
    nom = input("Nom : ").strip()
    courriel = demander_courriel("Courriel : ") if nom else ""
    if not courriel:
        print("Ajout annulé.")
        return
    telephone = normaliser_telephone(input("Téléphone (facultatif) : "))
    employe = {"nom": nom, "courriel": courriel, "telephone": telephone, "disponible": True}
    enregistrer_liste(FICHIER_EMPLOYES, [*lire_liste(FICHIER_EMPLOYES), employe])
    print(f"{nom} est ajouté et disponible.")


def changer_disponibilite() -> None:
    employes = lire_liste(FICHIER_EMPLOYES)
    if employe := choisir(employes):
        employe["disponible"] = not employe["disponible"]
        enregistrer_liste(FICHIER_EMPLOYES, employes)


def supprimer_employe() -> None:
    employes = lire_liste(FICHIER_EMPLOYES)
    if employe := choisir(employes):
        employes.remove(employe)
        enregistrer_liste(FICHIER_EMPLOYES, employes)
        print(f"{employe['nom']} est supprimé.")


def creer_commande(numero: str) -> bool:
    print(f"La commande {numero} n'existe pas encore. Son statut :")
    for rang, statut in enumerate(STATUTS, 1):
        print(f"  {rang}. {statut}")
    choix = input("Ton choix : ").strip()
    if choix not in ("1", "2", "3"):
        return False
    statut, jour = STATUTS[int(choix) - 1], None
    if statut != "livrée" and (saisie := input("Livraison prévue, AAAA-MM-JJ (facultatif) : ")):
        try:
            jour = date.fromisoformat(saisie.strip()).isoformat()
        except ValueError:
            print("Date non reconnue, elle reste vide.")
    commandes = charger_commandes() | {numero: {"statut": statut, "date_estimee": jour}}
    lignes = ",\n".join(
        f"  {json.dumps(n)}: {json.dumps(c, ensure_ascii=False)}" for n, c in commandes.items()
    )
    FICHIER_COMMANDES.write_text(f"{{\n{lignes}\n}}\n", encoding="utf-8")
    return True


def ajouter_client() -> None:
    """Un courriel déjà connu reçoit la commande en plus des siennes."""
    nom = input("Nom du client : ").strip()
    courriel = demander_courriel("Courriel : ") if nom else ""
    references = extraire_references(input("Numéro de commande (ex. C103) : ")) if courriel else ()
    if len(references) != 1:
        print("Ajout annulé.")
        return
    [numero] = references
    clients = lire_liste(FICHIER_CLIENTS)
    if proprietaire := next((c for c in clients if numero in c["commandes"]), None):
        print(f"{numero} appartient déjà à {proprietaire['nom']}.")
        return
    if numero not in charger_commandes() and not creer_commande(numero):
        print("Ajout annulé.")
        return
    client = next((c for c in clients if c["courriel"].lower() == courriel.lower()), None)
    if client:
        client["commandes"].append(numero)
    else:
        clients.append({"nom": nom, "courriel": courriel, "commandes": [numero]})
    enregistrer_liste(FICHIER_CLIENTS, clients)
    print(f"{numero} est associée à {client['nom'] if client else nom}.")


def supprimer_client() -> None:
    clients = lire_liste(FICHIER_CLIENTS)
    if client := choisir(clients):
        clients.remove(client)
        enregistrer_liste(FICHIER_CLIENTS, clients)
        print(f"{client['nom']} est supprimé.")


def enregistrer_cle_gemini() -> None:
    if cle := getpass("Colle ta clé Gemini (rien ne s'affiche) : ").strip():
        enregistrer_secret("GEMINI_API_KEY", cle)
        print("Clé enregistrée.")


def activer_courriels() -> None:
    adresse = demander_courriel("Adresse Gmail qui enverra les alertes : ")
    if not adresse:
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


ACTIONS = {
    "1": ajouter_employe, "2": changer_disponibilite, "3": supprimer_employe,
    "4": enregistrer_cle_gemini, "5": activer_courriels, "6": desactiver_courriels,
    "7": ajouter_client, "8": supprimer_client,
}


def installer_modules() -> None:
    """Installe les modules manquants, même si le programme est lancé depuis VS Code."""
    if coffre.keyring is not None:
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
        afficher_employes(lire_liste(FICHIER_EMPLOYES))
        afficher_clients(lire_liste(FICHIER_CLIENTS))
        print("Clé Gemini :", "enregistrée" if lire_secret("GEMINI_API_KEY") else "manquante")
        actif = all(lire_secret(nom) for nom in VARIABLES_COURRIEL)
        print("Envoi des courriels :", "activé" if actif else "désactivé (simulation)")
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
