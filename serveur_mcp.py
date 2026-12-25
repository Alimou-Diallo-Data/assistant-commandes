from typing import TypedDict

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from main import charger_commandes

serveur = FastMCP("Suivi des commandes", log_level="WARNING")


class ResultatCommande(TypedDict):
    numero: str
    trouvee: bool
    statut: str | None
    date_estimee: str | None


@serveur.tool(
    structured_output=True,
    description="Consulte le statut et la date de livraison estimée d'une commande.",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    ),
)
def chercher_commande(numero: str) -> ResultatCommande:
    reference = numero.strip().upper()
    commande = charger_commandes().get(reference)
    return {
        "numero": reference,
        "trouvee": commande is not None,
        "statut": commande["statut"] if commande else None,
        "date_estimee": commande["date_estimee"] if commande else None,
    }


if __name__ == "__main__":
    serveur.run(transport="stdio")
