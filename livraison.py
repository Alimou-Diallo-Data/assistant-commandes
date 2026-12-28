"""Adresses de livraison et liens vers Google Maps."""

import re
from urllib.parse import urlencode

from base import CHAMPS_LIVRAISON

CODE_POSTAL = re.compile(r"([ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z])[ -]?(\d[ABCEGHJ-NPRSTV-Z]\d)")
# Abréviation et premières lettres du code postal.
PROVINCES = {
    "Québec": ("QC", "GHJ"), "Ontario": ("ON", "KLMNP"), "Nouveau-Brunswick": ("NB", "E"),
    "Nouvelle-Écosse": ("NS", "B"), "Île-du-Prince-Édouard": ("PE", "C"),
    "Terre-Neuve-et-Labrador": ("NL", "A"), "Manitoba": ("MB", "R"), "Saskatchewan": ("SK", "S"),
    "Alberta": ("AB", "T"), "Colombie-Britannique": ("BC", "V"), "Yukon": ("YT", "Y"),
    "Territoires du Nord-Ouest": ("NT", "X"), "Nunavut": ("NU", "X"),
}
COORDONNEES = re.compile(r"(-?\d{1,2}\.\d+), ?(-?\d{1,3}\.\d+)")
# « app. 4 » et « C.P. 120 » : seul le numéro est gardé.
PREFIXES = {
    "appartement": r"^(?:appartement|appt?\b\.?|#)\s*",
    "boite_postale": r"^(?:bo[iî]te postale|case postale|[cb]\.? ?p\b\.?)\s*",
}
LONGUEURS = {"contenu": 300, "adresse": 120, "ville": 60}


def lire_livraison(formulaire: dict, obligatoire: bool) -> dict[str, str]:
    """Champs nettoyés. ValueError avec un message pour la personne si l'adresse est incomplète."""
    valeurs = {
        champ: " ".join(formulaire.get(champ, "").split())[:LONGUEURS.get(champ, 30)]
        for champ in CHAMPS_LIVRAISON
    }
    for champ, prefixe in PREFIXES.items():
        valeurs[champ] = re.sub(prefixe, "", valeurs[champ], flags=re.IGNORECASE)
    # « 4-1200 rue Peel » : l'appartement est écrit devant le numéro.
    if not valeurs["appartement"] and (
        coupe := re.fullmatch(r"(\w{1,6}) ?- ?(\d+\w?\b.*)", valeurs["adresse"])
    ):
        valeurs["appartement"], valeurs["adresse"] = coupe.groups()
    if obligatoire and not valeurs["contenu"]:
        raise ValueError("Indiquez ce que vous voulez commander.")
    saisie = any(valeurs[c] for c in CHAMPS_LIVRAISON if c not in ("contenu", "province"))
    if not saisie and not obligatoire:
        return valeurs | {"province": ""}
    if not re.search(r"\d", valeurs["adresse"]) or not re.search(r"[^\W\d]{2}", valeurs["adresse"]):
        raise ValueError("Indiquez le numéro et la rue de livraison.")
    if not valeurs["ville"]:
        raise ValueError("Indiquez la ville.")
    if valeurs["province"] not in PROVINCES:
        raise ValueError("Choisissez une province.")
    if not (code := CODE_POSTAL.fullmatch(valeurs["code_postal"].upper())):
        raise ValueError("Le code postal doit ressembler à H2X 1Y4.")
    if code[0][0] not in PROVINCES[valeurs["province"]][1]:
        raise ValueError(
            f"Le code postal {code[1]} {code[2]} n’est pas dans cette province "
            f"({valeurs['province']})."
        )
    return valeurs | {"code_postal": f"{code[1]} {code[2]}"}


def lire_position(saisie: str) -> str:
    """Coordonnées du téléphone, ou nom d'un lieu."""
    position = " ".join(saisie.split())[:120]
    if trouvees := COORDONNEES.fullmatch(position):
        latitude, longitude = float(trouvees[1]), float(trouvees[2])
        if abs(latitude) > 90 or abs(longitude) > 180:
            raise ValueError("Ces coordonnées n’existent pas.")
        return f"{latitude:.5f},{longitude:.5f}"
    if len(re.findall(r"[^\W\d]", position)) < 3:
        raise ValueError("Indiquez une ville, une adresse ou un lieu connu.")
    return position


def est_gps(position: str) -> bool:
    return bool(COORDONNEES.fullmatch(position))


def formater_adresse(commande: dict) -> str:
    if not commande["adresse"]:
        return ""
    morceaux = [commande["adresse"]]
    if commande["appartement"]:
        morceaux.append(f"app. {commande['appartement']}")
    if commande["boite_postale"]:
        morceaux.append(f"C.P. {commande['boite_postale']}")
    morceaux.append(f"{commande['ville']} ({commande['province']}) {commande['code_postal']}")
    return ", ".join(morceaux)


def carte(position: str) -> str:
    """Carte à insérer dans une page. Google ne reçoit que la position du colis."""
    return "https://maps.google.com/maps?" + urlencode(
        {"q": position, "z": 13, "hl": "fr", "output": "embed"}
    )


def itineraire(commande: dict) -> str:
    """Lien officiel, sans clé, de la position du colis jusqu'à l'adresse."""
    adresse = ""
    if commande["adresse"]:
        # Ni l'appartement ni la boîte postale : Google Maps n'en a pas besoin.
        adresse = ", ".join(
            [commande["adresse"], commande["ville"], commande["code_postal"], "Canada"]
        )
    if commande["position"] and adresse:
        page, lieux = "dir", {"origin": commande["position"], "destination": adresse}
    else:
        page, lieux = "search", {"query": commande["position"] or adresse}
    return f"https://www.google.com/maps/{page}/?" + urlencode({"api": 1, **lieux})
