# Assistant de suivi des commandes

Un assistant Python qui consulte un registre de commandes fictives et prépare un brouillon de réponse client. Le brouillon reste dans le terminal.

## Installation sur Windows

Ouvre PowerShell dans le dossier du projet. Avec Python 3.12 ou plus récent, crée l’environnement dédié à MCP et installe sa dépendance.

```powershell
python -m venv .venv-mcp
& .\.venv-mcp\Scripts\python.exe -m pip install -r .\requirements-mcp.txt
```

Si Python est installé via `uv` et que `python` est introuvable, utilise le chemin complet de `python.exe` pour la première commande.

## Utilisation rapide sur Windows

1. `configurer.bat` : employés, clé Gemini et envoi des alertes.
2. `lancer.bat` : démarre l’assistant.

Ces deux fichiers installent aussi l’environnement au premier lancement.

## Démo sans clé API

```powershell
'Où en est ma commande C102 ?' | & .\.venv-mcp\Scripts\python.exe -B .\main.py
& .\.venv-mcp\Scripts\python.exe -B .\client_mcp.py C102
& .\.venv-mcp\Scripts\python.exe -B .\client_mcp.py C999
```

La première commande montre le brouillon local. La deuxième découvre l’outil MCP `chercher_commande` et récupère le statut et la date estimée de `C102`. La troisième montre la réponse du serveur pour une référence inconnue.

Le programme reconnaît aussi `C-102`, `c 102` et `102`.

## Démo avec Gemini et MCP

Charge ta clé Gemini dans le terminal. La saisie est masquée.

```powershell
$env:GEMINI_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'Clé Gemini' -AsSecureString)).Password
'Où en est ma commande C102 ?' | & .\.venv-mcp\Scripts\python.exe -B .\main.py --mode agent-mcp
```

L’agent lit le message brut du client et choisit un outil :

| Outil | Quand |
|---|---|
| `chercher_commande` | Le client donne un numéro. Le serveur MCP consulte `commandes.json`. |
| `demander_precision` | Le numéro manque ou la demande est ambiguë. |
| `transferer_humain` | Réclamation, annulation, remboursement ou hors sujet. |

Python limite ses choix : il refuse tout numéro que le client n’a pas écrit, toute réponse rédigée sans consultation et toute date absente du registre, et arrête l’échange après six tours. Une demande simple utilise deux appels à Gemini.

Le mode `agent` fait la même chose sans MCP. Les modes `local`, `gemini` et `openai` demandent un numéro et rédigent directement le brouillon. Le mode `openai` utilise `OPENAI_API_KEY`.

## Alerter un employé

Quand l’agent transfère une demande, Python choisit un employé disponible et le prévient. Sans configuration, l’alerte est simulée avec `employes.exemple.json`.

Double-clique sur `configurer.bat` pour ajouter les employés, changer leur disponibilité et activer l’envoi des courriels. C’est à faire une seule fois : les clés sont gardées dans le gestionnaire d’identification de Windows, jamais dans un fichier du projet.

`disponible` dit si l’employé peut recevoir des demandes. `jours`, `debut` et `fin` sont facultatifs et s’ajoutent directement dans `employes.json`. Entre plusieurs employés libres, le programme prend celui qui a reçu le moins de demandes dans la journée.

| Moyen | Configuration |
|---|---|
| Texto | `telephone` au format `+15145550101`, et les variables `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` et `TWILIO_NUMERO` |
| Courriel | `courriel`, et un mot de passe d’application Gmail enregistré avec `configurer.bat` |
| Notification gratuite | `sujet_ntfy`, suivi dans l’application ntfy |

Le premier moyen configuré est utilisé, dans cet ordre.

Gemini fournit seulement le motif : il ne choisit ni l’employé ni le numéro. Chaque demande est gardée dans `demandes.jsonl`, même si l’envoi échoue. Ce fichier et `employes.json` restent hors de GitHub.

## Vérifications

```powershell
& .\.venv-mcp\Scripts\python.exe -B .\test_commandes.py -v
& .\.venv-mcp\Scripts\python.exe -B .\evaluer_brouillons.py
& .\.venv-mcp\Scripts\python.exe -B .\evaluer_brouillons.py --mode agent-mcp --limite 10
& .\.venv-mcp\Scripts\python.exe -B .\evaluer_brouillons.py --mode agent-mcp
```

Les tests simulent Gemini et OpenAI, mais interrogent le vrai serveur MCP.

Sans option, l’évaluation contrôle les brouillons locaux. Avec `--mode agent-mcp`, elle envoie à Gemini les 60 messages de `cas_agent.json` et vérifie l’action choisie, puis la référence, le statut et la date du brouillon. Compte environ deux appels à Gemini par cas. `--limite 10` lance un échantillon réparti sur toute la liste et `--categorie transfert` une seule catégorie.

Chaque évaluation écrit un journal dans `journaux/`, une ligne JSON par cas. Les messages de test sont inventés.

Si Gemini est surchargé (429 ou 5xx), le programme réessaie après 2, 10 puis 30 secondes.

## Résultats

Évaluation du 24 décembre 2026 avec `gemini-3.5-flash-lite`, en mode `agent-mcp`. Chaque score vient d’un seul passage.

| Passage | Score |
|---|---|
| 50 cas, avant corrections | 42/50 |
| Les mêmes 50 cas, après corrections | 50/50 |
| 10 nouveaux cas, sans retoucher l’agent | 9/10 |

Le 50/50 est flatteur, car les corrections ont été faites en regardant ces cas. Le 9/10 donne une meilleure idée du comportement sur des messages inconnus, mais sur un petit échantillon.

Sur les 8 échecs du premier passage :

- 3 venaient du programme, qui coupait en deux les réponses reçues en plusieurs morceaux ;
- 1 venait d’un contrôle trop strict, qui refusait « commande n°101 » ;
- 4 venaient de l’agent, dont une date de livraison inventée (« 15 décembre 2023 »).

Depuis, Python compare chaque date du brouillon au registre. Si elle n’y figure pas, l’agent doit réécrire son texte, et un deuxième refus envoie la demande à un humain.

## Limites

- Le programme ne vérifie pas l’identité du client. Dans le cas 58, le client cite la commande de son voisin et l’agent en donne le statut. Avant un usage réel, il faudrait demander une preuve, comme le courriel ou le code postal de la commande.
- Le registre compte trois commandes fictives et tous les messages de test sont inventés.
- La disponibilité vient d’un fichier rempli à la main, pas d’un vrai calendrier.

## Fichiers du projet

| Fichier | Rôle |
|---|---|
| `main.py` | Interface du terminal, recherche et génération du brouillon |
| `commandes.json` | Registre fictif |
| `alertes.py` | Choix de l’employé disponible et envoi de l’alerte |
| `employes.exemple.json` | Employés fictifs, à copier dans `employes.json` |
| `configurer.py` | Menu de configuration |
| `coffre.py` | Lecture et enregistrement des clés |
| `configurer.bat`, `lancer.bat` | Lanceurs pour Windows |
| `serveur_mcp.py` | Outil de consultation en lecture seule |
| `client_mcp.py` | Démo de découverte et d’appel de l’outil |
| `test_commandes.py` | Tests automatiques |
| `evaluer_brouillons.py` | Évaluation des brouillons et des choix de l’agent |
| `cas_agent.json` | Les 60 messages de test et les actions attendues |
| `requirements-mcp.txt` | Dépendances : SDK MCP et keyring |
