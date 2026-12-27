import argparse
import json
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError

from coffre import lire_secret
from main import (
    ERREURS_ATTENDUES,
    MODELE_GEMINI,
    Commande,
    charger_commandes,
    chercher_commande_mcp,
    executer_agent,
    expliquer_erreur,
    extraire_dates,
    extraire_references,
    normaliser,
    preparer_brouillon,
)

FICHIER_CAS = Path(__file__).with_name("cas_agent.json")
DOSSIER_JOURNAUX = Path(__file__).with_name("journaux")


DATE_ABSENTE = re.compile(
    r"\b(?:aucun\w*|pas de|inconnu\w*|indisponible\w*|non disponible\w*|non communique\w*|"
    r"pas encore|n['’]est pas|n['’]avons pas|ne disposons pas|reste a determiner)\b"
)
ESTIMATION = re.compile(r"\b(?:estim\w*|prevision\w*|prevu\w*|devrait)\b")
LIVREE = re.compile(r"\b(?:est|a ete) (?:deja |bien )?livree?\b")


def motif_statut(statut: str) -> str:
    """Accepte « expédié » pour « expédiée » et « en cours de préparation »."""
    motif = re.escape(normaliser(statut)).replace(r"en\ ", r"en\ (?:cours\ de\ )?")
    return rf"\b{motif}?\b" if motif.endswith("ee") else rf"\b{motif}\b"


def evaluer_brouillon(commandes: dict[str, Commande | None], brouillon: str) -> list[str]:
    """Contrôle un brouillon ; une commande vaut None si elle est introuvable."""
    texte = normaliser(brouillon)
    trouvees = [c for c in commandes.values() if c]
    en_cours = [c for c in trouvees if c["statut"] != "livrée"]
    dates_attendues = {d for c in en_cours for d in extraire_dates(c["date_estimee"] or "")}
    erreurs = []

    # « commande n°101 » désigne aussi C101.
    references = extraire_references(re.sub(r"(?i)\bn\s?[°ºo]\s?(?=\d)", "C", brouillon))
    if references != set(commandes):
        erreurs.append("Référence absente ou différente.")
    for commande in trouvees:
        if not re.search(motif_statut(commande["statut"]), texte):
            erreurs.append(f"Statut attendu : {commande['statut']}.")
    if len(en_cours) == len(trouvees) and LIVREE.search(texte):
        erreurs.append("Commande annoncée livrée à tort.")
    if extraire_dates(texte) != dates_attendues:
        erreurs.append("Date absente, fausse ou en trop.")
    if re.search(r"\b\d{4}-\d{2}-\d{2}\b", texte):
        erreurs.append("La date doit être écrite en toutes lettres.")
    if dates_attendues and not ESTIMATION.search(texte):
        erreurs.append("La date doit être présentée comme une estimation.")
    if any(c["date_estimee"] is None for c in en_cours) and not (
        re.search(r"\bdate\b", texte) and DATE_ABSENTE.search(texte)
    ):
        erreurs.append("Le brouillon doit indiquer qu’aucune date estimée n’est connue.")
    if trouvees and not en_cours and ESTIMATION.search(texte):
        erreurs.append("Une commande livrée ne doit pas avoir de date estimée.")
    return erreurs


def evaluer_local() -> bool:
    reussites = 0
    commandes = charger_commandes()
    for numero, commande in commandes.items():
        brouillon = preparer_brouillon(numero, commande)
        erreurs = evaluer_brouillon({numero: commande}, brouillon)
        afficher(numero, brouillon, erreurs)
        reussites += not erreurs
    print(f"\nBrouillons conformes : {reussites}/{len(commandes)}")
    return reussites == len(commandes)


def afficher(titre: str, texte: str, erreurs: list[str]) -> None:
    print(f"{titre} : {'À relire' if erreurs else 'OK'}\n  {texte}")
    for erreur in erreurs:
        print(f"  - {erreur}")


def choisir_cas(cas: list[dict], categorie: str | None, limite: int | None) -> list[dict]:
    """Filtre par catégorie, puis garde un échantillon réparti sur toute la liste."""
    cas = [c for c in cas if categorie in (None, c["categorie"])]
    if limite is None or limite >= len(cas):
        return cas
    return [cas[i * len(cas) // limite] for i in range(limite)]


def executer_cas(cas: dict, cle: str, rechercher: Callable, commandes: dict) -> dict:
    recherches, questions = [], []

    def rechercher_et_noter(numero: str) -> Commande | None:
        recherches.append(numero)
        return rechercher(numero)

    def repondre(question: str) -> str:
        questions.append(question)
        return cas.get("reponse_client", "") if len(questions) == 1 else ""

    reponse = executer_agent(cle, cas["message"], rechercher_et_noter, repondre)
    erreurs = []
    if reponse.action not in cas["actions"]:
        erreurs.append(f"Action attendue : {' ou '.join(cas['actions'])}.")
    elif reponse.action == "brouillon":
        attendues = {numero: commandes.get(numero) for numero in cas["commandes"]}
        erreurs = evaluer_brouillon(attendues, reponse.texte)
    return {
        "action": reponse.action, "texte": reponse.texte,
        "recherches": recherches, "questions": questions, "erreurs": erreurs,
    }


def evaluer_agent(mode: str, cle: str, selection: list[dict]) -> bool:
    commandes = charger_commandes()
    rechercher = chercher_commande_mcp if mode == "agent-mcp" else commandes.get
    DOSSIER_JOURNAUX.mkdir(exist_ok=True)
    chemin = DOSSIER_JOURNAUX / f"{datetime.now():%Y-%m-%d_%Hh%Mm%Ss}.jsonl"
    bilan = {c["categorie"]: [0, 0] for c in selection}
    non_evalues = 0

    with chemin.open("w", encoding="utf-8") as journal:
        for cas in selection:
            debut = time.monotonic()
            arret = False
            try:
                resultat = executer_cas(cas, cle, rechercher, commandes)
            except ERREURS_ATTENDUES as erreur:
                resultat = {"panne": expliquer_erreur(erreur)}
                # Quota épuisé ou clé refusée : les cas suivants échoueraient aussi.
                arret = isinstance(erreur, HTTPError) and erreur.code in (401, 403, 429)

            ligne = {
                "cas": cas["id"], "categorie": cas["categorie"], "message": cas["message"],
                "actions_attendues": cas["actions"], "mode": mode, "modele": MODELE_GEMINI,
                "duree_s": round(time.monotonic() - debut, 1), **resultat,
            }
            journal.write(json.dumps(ligne, ensure_ascii=False) + "\n")
            journal.flush()

            titre = f"[{cas['id']}] {cas['message']}"
            if "panne" in resultat:
                non_evalues += 1
                print(f"{titre} : non évalué\n  {resultat['panne']}")
            else:
                texte = f"{resultat['action']} > {resultat['texte']}"
                afficher(titre, texte, resultat["erreurs"])
                bilan[cas["categorie"]][0] += not resultat["erreurs"]
                bilan[cas["categorie"]][1] += 1
            if arret:
                print("Arrêt de l’évaluation.")
                break

    print("\nRésultats par catégorie")
    for categorie, (reussis, evalues) in bilan.items():
        print(f"  {categorie:<14} {reussis}/{evalues}")
    reussis, evalues = (sum(colonne) for colonne in zip(*bilan.values(), strict=True))
    print(f"  {'total':<14} {reussis}/{evalues}")
    if non_evalues:
        print(f"Cas non évalués à cause d’une panne : {non_evalues}")
    print(f"Journal : {chemin}")
    return reussis == evalues == len(selection)


def main() -> int:
    tous = json.loads(FICHIER_CAS.read_text(encoding="utf-8"))
    parseur = argparse.ArgumentParser(description="Évaluation des brouillons et de l’agent")
    parseur.add_argument("--mode", choices=("local", "agent", "agent-mcp"), default="local")
    parseur.add_argument("--limite", type=int, help="nombre de cas à lancer")
    parseur.add_argument("--categorie", choices=sorted({c["categorie"] for c in tous}))
    options = parseur.parse_args()
    if options.limite is not None and options.limite < 1:
        parseur.error("--limite doit valoir au moins 1")
    if options.mode == "local":
        return 0 if evaluer_local() else 1

    cle = lire_secret("GEMINI_API_KEY")
    if not cle:
        sys.exit("Configure GEMINI_API_KEY.")
    selection = choisir_cas(tous, options.categorie, options.limite)
    return 0 if evaluer_agent(options.mode, cle, selection) else 1


if __name__ == "__main__":
    sys.exit(main())
