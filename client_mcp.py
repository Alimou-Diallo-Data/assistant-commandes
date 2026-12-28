import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

import base

SERVEUR = Path(__file__).with_name("serveur_mcp.py")


@asynccontextmanager
async def ouvrir_session() -> AsyncIterator[ClientSession]:
    parametres = StdioServerParameters(
        command=sys.executable, args=["-B", str(SERVEUR)],
        env=get_default_environment() | {"ASSISTANT_BASE": str(base.FICHIER_BASE)},
    )
    async with (
        stdio_client(parametres) as (lecture, ecriture),
        ClientSession(lecture, ecriture) as session,
    ):
        await session.initialize()
        yield session


async def appeler_serveur(numero: str) -> dict:
    async with ouvrir_session() as session:
        resultat = await session.call_tool("chercher_commande", {"numero": numero})
    if resultat.isError or resultat.structuredContent is None:
        raise RuntimeError("le serveur MCP n’a pas renvoyé de résultat exploitable")
    return resultat.structuredContent


async def lister_outils() -> list[str]:
    async with ouvrir_session() as session:
        return [outil.name for outil in (await session.list_tools()).tools]


if __name__ == "__main__":
    parseur = argparse.ArgumentParser(description="Consultation d’une commande via MCP")
    parseur.add_argument("numero", help="Référence de la commande, par exemple C102")
    numero = parseur.parse_args().numero
    print("Outils MCP :", ", ".join(asyncio.run(lister_outils())))
    print(json.dumps(asyncio.run(appeler_serveur(numero)), ensure_ascii=False, indent=2))
