# Assistant de suivi des commandes

Un assistant de service client en Python. Il répond aux questions sur une commande avec Gemini et MCP, reconnaît ce qu’il ne doit pas traiter seul, et confie ces demandes à un employé disponible. L’employé approuve ou refuse, et le client reçoit la décision par courriel. Le client peut aussi commander, suivre son colis sur une carte et consulter son historique.

![Page d’accueil](captures/accueil.png)

![Commande avec suggestions d’adresses](captures/commander.png)

![Espace client](captures/client.png)

![Activité, pour le responsable](captures/activite.png)

![Décision d’un employé](captures/employe.png)

Les données des captures et le nom « Comptoir des colis » sont fictifs. Le nom se change avec `NOM_SERVICE` dans `web.py`. La police Schibsted Grotesk est distribuée sous licence OFL.

## Utilisation sur Windows

Il faut Python 3.12 ou plus récent.

1. **`configurer.bat`**, une seule fois : clé Gemini, envoi des courriels, mot de passe du responsable et, si tu en as une, clé de Postes Canada.
2. **`lancer.bat`** : ouvre le site dans le navigateur, sur `http://127.0.0.1:5000`. Si un ancien exemplaire tourne encore, il est remplacé.
3. Avec l’**accès du responsable**, ajoute l’équipe, les clients et leurs commandes. Chaque employé reçoit un code par courriel, puis choisit son mot de passe.

L’envoi des courriels demande un mot de passe d’application Gmail, créé une fois pour l’adresse qui envoie. Les employés et les clients n’ont rien à configurer. Sans cette étape, tout fonctionne en simulation.

## Parcours d’une demande

1. Le client pose sa question sans rien fournir. Si elle porte sur une commande, l’assistant demande le numéro et le courriel une seule fois, puis reprend la question. Le client ne voit que ses commandes.
2. L’agent répond, demande une précision ou transfère à un humain.
3. Pour un transfert, le programme choisit un employé disponible, celui qui a reçu le moins de demandes dans la journée.
4. L’employé décide sur le site, ou répond **1** (approuver) ou **0** (refuser) au courriel.
5. Sans décision après 15 minutes, la demande passe à un autre employé disponible.
6. Le client est prévenu à la réception de sa demande, puis à la décision.

Le client commande lui-même sur la page **Commander**, avec son adresse, et au besoin son appartement et sa boîte postale. Le responsable peut aussi créer la commande. Avec une clé AdresseComplète, le formulaire propose les adresses de Postes Canada pendant la saisie et se remplit au clic. L’adresse est aussi vérifiée avant l’enregistrement : une adresse inconnue ou un mauvais code postal est refusé. Le numéro est tiré au hasard et envoyé par courriel. Un visiteur ne le voit jamais à l’écran, car il pourrait avoir tapé le courriel de quelqu’un d’autre. Le statut et la date se modifient ensuite dans la fiche du client.

Quand le colis est expédié, l’équipe indique où il se trouve sur la page **Livraisons**, en écrivant un lieu ou avec la position du téléphone. Le client voit la carte Google Maps sur sa page et peut ouvrir le trajet jusqu’à son adresse.

La page **Activité** du responsable donne les commandes par état, puis le nombre de commandes, de clients, d’expéditions et de livraisons par jour, par mois ou par année, avec le détail par client.

Une livraison ne peut pas être prévue dans le passé ni dans plus d’un an. Si la date passe sans livraison, la commande est signalée en retard et l’assistant le dit au client.

Chaque client a une fiche avec ses commandes, leurs changements de statut et toutes ses demandes. L’équipe y accède depuis une demande, et le client voit son propre historique. Les discussions avec l’assistant ne sont pas conservées, sauf le message d’une demande transférée.

La décision concerne les remboursements, les annulations et les retours. Pour le reste, l’employé contacte directement le client.

## Comment l’agent est encadré

| Outil | Quand |
|---|---|
| `chercher_commande` | Le client donne un numéro. Le serveur MCP consulte la base. |
| `demander_precision` | Le numéro manque ou la demande est ambiguë. |
| `transferer_humain` | Réclamation, annulation, remboursement ou hors sujet. |

Python limite ses choix : il refuse tout numéro que le client n’a pas écrit, toute réponse rédigée sans consultation et toute date absente du registre, et arrête l’échange après six tours. Une demande simple utilise deux appels à Gemini.

Côté employés :

- Gemini fournit seulement le motif. Il ne choisit ni l’employé, ni l’adresse, ni la décision.
- Une réponse par courriel n’est acceptée que si elle vient de l’employé choisi et contient le code unique de la demande. Le programme cherche seulement ces codes dans la boîte, sans rien modifier.
- Chaque employé a son compte. Le site garde le nom de la personne qui a décidé.
- Le responsable gère l’équipe et les clients, mais ne décide pas des demandes.
- La première décision est définitive.
- Un employé qui est aussi client ne reçoit jamais sa propre demande : elle va à un collègue.
- Les clés sont gardées dans le gestionnaire d’identification de Windows. La base `assistant.db` reste hors de GitHub.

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

Cette évaluation porte sur l’agent. Elle a été faite avant l’ajout du site, des alertes et de la base de données, sans changement de consigne depuis pour ces messages. Pour un client déjà identifié, la consigne contient en plus la liste de ses commandes, et ce cas n’a pas encore été évalué.

## Limites

- Le site fonctionne sur un seul ordinateur. Une mise en ligne demanderait HTTPS, un vrai serveur web et des sauvegardes.
- Un numéro de commande et un courriel suffisent pour s’identifier. Un code envoyé par courriel serait plus sûr.
- La position du colis change quand un employé l’indique. Ce n’est pas un suivi GPS en continu.
- La carte utilise l’adresse d’intégration sans clé de Google Maps, qui n’est pas documentée. Si elle cessait de fonctionner, le lien vers Google Maps resterait. L’API officielle demande une clé.
- Les adresses acceptées sont canadiennes. La vérification par Postes Canada est payante après l’essai gratuit. Sans clé, ou pendant une panne du service, le site contrôle seulement le format et la province du code postal, et l’adresse est marquée « à vérifier ».
- La boîte postale et l’appartement ne sont pas vérifiés.
- Le programme transmet la décision, mais n’effectue aucun remboursement.
- Les réponses par courriel et les relais sont traités pendant que le site est ouvert.
- La disponibilité est réglée à la main, sans lien avec un calendrier.
- Les messages de test sont inventés.

## Vérifications

```powershell
& .\.venv-mcp\Scripts\python.exe -B .\test_commandes.py
& .\.venv-mcp\Scripts\python.exe -B .\evaluer_brouillons.py --mode agent-mcp --limite 10
```

Les 84 tests simulent Gemini, OpenAI, Postes Canada et les courriels, mais interrogent le vrai serveur MCP. L’évaluation envoie à Gemini les messages de `cas_agent.json`, vérifie l’action choisie puis la référence, le statut et la date du brouillon, et écrit un journal dans `journaux/`. Sans `--limite`, elle lance les 60 cas, soit environ 120 appels.

Le terminal reste disponible avec `main.py --mode` suivi de `local`, `openai`, `gemini`, `agent` ou `agent-mcp`.

## Fichiers du projet

| Fichier | Rôle |
|---|---|
| `web.py`, `templates/`, `static/` | Site : espace client et espace employé |
| `main.py` | Agent, appels à Gemini et OpenAI, mode terminal |
| `alertes.py` | Choix de l’employé et envoi des messages |
| `suivi.py` | Décisions, relais entre employés, réponse au client |
| `postes.py` | Suggestions et vérification des adresses avec Postes Canada |
| `livraison.py` | Adresses, position des colis et liens Google Maps |
| `statistiques.py` | Chiffres de la page Activité |
| `base.py` | Base de données SQLite |
| `serveur_mcp.py`, `client_mcp.py` | Consultation des commandes avec MCP |
| `configurer.py`, `coffre.py` | Configuration et protection des clés |
| `evaluer_brouillons.py`, `cas_agent.json` | Évaluation de l’agent sur 60 messages |
| `test_commandes.py` | Tests automatiques |
| `commandes.json` | Commandes fictives chargées à la création de la base |
