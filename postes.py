"""Suggestions et vérification d'adresses avec AdresseComplète, de Postes Canada."""

import json
import re
from difflib import get_close_matches
from urllib.parse import urlencode
from urllib.request import urlopen

from coffre import lire_secret
from livraison import PREFIXES, PROVINCES
from main import normaliser

ADRESSE_SERVICE = "https://ws1.postescanada-canadapost.ca/AddressComplete/Interactive/"
FIND, RETRIEVE = "Find/v2.10", "Retrieve/v2.11"
PROFONDEUR = 3
ERREURS = (OSError, RuntimeError, ValueError, KeyError, TypeError)
# Mots trop courants pour prouver qu'il s'agit de la même rue.
MOTS_COURANTS = set(
    "rue av ave avenue boul boulevard ch chemin rang route rte place pl cote montee allee "
    "st street rd road dr drive cres croissant ouest est nord sud o e n s w west east north south "
    "de du des la le les l d saint sainte ste".split()
)


class AdresseInconnue(ValueError):
    """Postes Canada a répondu, et l'adresse ne convient pas."""


def actif() -> bool:
    return bool(lire_secret("POSTES_CANADA_CLE"))


def appeler(methode: str, cle: str, **parametres) -> list[dict]:
    requete = urlencode({"Key": cle, **parametres})
    # L'adresse complète contient la clé : ne jamais l'afficher.
    with urlopen(f"{ADRESSE_SERVICE}{methode}/json3.ws?{requete}", timeout=8) as reponse:
        elements = json.load(reponse)["Items"]
    if elements and "Error" in elements[0]:
        raise RuntimeError(f"Postes Canada : {elements[0]['Description']}")
    return elements


def suggerer(recherche: str, dans: str = "") -> list[dict]:
    """Adresses proposées. « dans » ouvre un immeuble ou une rue déjà proposé."""
    options = {"LastId": dans} if dans else {}
    trouves = appeler(
        FIND, lire_secret("POSTES_CANADA_CLE"), SearchTerm=recherche, Country="CAN",
        LanguagePreference="fr", **options,
    )
    return [
        {"id": t["Id"], "texte": t["Text"], "detail": t.get("Description") or "",
         "ouvrir": t["Next"] != "Retrieve"}
        for t in trouves
    ]


def detailler(identifiant: str) -> dict[str, str]:
    """Les champs du formulaire pour une adresse choisie."""
    fiches = appeler(RETRIEVE, lire_secret("POSTES_CANADA_CLE"), Id=identifiant)
    if not fiches:
        raise AdresseInconnue("Postes Canada ne trouve plus cette adresse.")
    fiche = next((f for f in fiches if f.get("Language") in ("FRE", "FRA")), fiches[0])
    unite, rue = fiche.get("SubBuilding") or "", fiche["Line1"]
    if unite:
        # « 405-2229 Rue Sainte-Catherine E » : l'appartement a son propre champ.
        rue = re.sub(r"^\S+-(?=\d)", "", rue)
    provinces = {code: nom for nom, (code, _) in PROVINCES.items()}
    return {
        "adresse": rue,
        "appartement": re.sub(PREFIXES["appartement"], "", unite, flags=re.IGNORECASE),
        "boite_postale": fiche.get("POBoxNumber") or "",
        "ville": fiche["City"], "province": provinces[fiche["ProvinceCode"]],
        "code_postal": fiche["PostalCode"],
    }


def mots(texte: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", normaliser(texte))


def meme_adresse(saisie: str, trouvee: str) -> bool:
    """Même numéro, et au moins un mot du nom de la rue en commun, à une faute de frappe près."""
    numero, *rue = mots(saisie)
    autre_numero, *autre_rue = mots(trouvee) or [""]
    noms = [mot for mot in autre_rue if mot not in MOTS_COURANTS]
    return numero == autre_numero and (
        not noms or any(get_close_matches(mot, noms, n=1, cutoff=0.8) for mot in rue)
    )


def sans_unite(texte: str) -> str:
    return re.sub(r"^\S+-(?=\d)", "", texte)


def chercher(livraison: dict, appartement: str) -> dict | None:
    """Fiche de l'adresse saisie. Les immeubles proposés sont ouverts au besoin."""
    recherche = " ".join([
        f"{appartement}-{livraison['adresse']}" if appartement else livraison["adresse"],
        livraison["ville"], PROVINCES[livraison["province"]][0], livraison["code_postal"],
    ])
    code, dans = mots(livraison["code_postal"]), ""
    for _ in range(PROFONDEUR):
        # « 405 rue X » fait aussi remonter les appartements 405 des autres immeubles.
        proches = [
            s for s in suggerer(recherche, dans)
            if meme_adresse(livraison["adresse"], sans_unite(s["texte"]))
        ]
        if not proches:
            return None
        # Le bon code postal d'abord, puis une adresse précise plutôt qu'un immeuble.
        choix = min(proches, key=lambda s: (
            mots(f"{s['texte']} {s['detail']}")[-2:] != code, s["ouvrir"]
        ))
        if not choix["ouvrir"]:
            return detailler(choix["id"])
        dans = choix["id"]
    return None


def verifier(livraison: dict) -> dict:
    """Corrections à apporter. Vide si aucune clé n'est enregistrée."""
    if not actif():
        return {}
    unite = livraison["appartement"]
    fiche = (chercher(livraison, unite) if unite else None) or chercher(livraison, "")
    if not fiche:
        raise AdresseInconnue(
            "Postes Canada ne trouve pas cette adresse. Vérifiez le numéro, la rue et la ville, "
            "ou choisissez une des suggestions."
        )
    if mots(fiche["code_postal"]) != mots(livraison["code_postal"]):
        raise AdresseInconnue(
            f"Pour cette adresse, Postes Canada indique le code postal {fiche['code_postal']} "
            f"à {fiche['ville']}. Corrigez-le si c’est bien votre adresse."
        )
    # Le code postal suffit : la ville peut être un ancien nom ou un arrondissement.
    return {"verifiee": 1, "ville": fiche["ville"]}
