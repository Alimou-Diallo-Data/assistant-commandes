import importlib.util
import io
import json
import re
import smtplib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

import alertes
import base
import coffre
import configurer
import evaluer_brouillons
import livraison
import main
import postes
import statistiques
import suivi
from evaluer_brouillons import choisir_cas, evaluer_brouillon

COMMANDES = {
    "C101": {"statut": "en préparation", "date_estimee": None},
    "C102": {"statut": "expédiée", "date_estimee": "2026-12-28"},
    "C103": {"statut": "livrée", "date_estimee": None},
}

DEMANDE = {
    "numero": "D0001", "employe": "Awa", "courriel": "awa@example.com",
    "texte": "Demande D0001", "alerte": "simulation",
    "client_prevenu": False, "etat": "transférée",
}



def setUpModule():
    # Les tests ne doivent jamais lire ni utiliser les vraies clés enregistrées.
    unittest.enterModuleContext(patch.object(coffre, "keyring", None))
    # Date fixe : les tests donnent le même résultat quel que soit le jour.
    unittest.enterModuleContext(
        patch.object(base, "aujourd_hui", return_value=date(2026, 12, 24))
    )
    dossier = Path(unittest.enterModuleContext(TemporaryDirectory()))
    unittest.enterModuleContext(patch.object(base, "FICHIER_BASE", dossier / "test.db"))


def gemini(*parties, fin="STOP"):
    contenu = {"role": "model", "parts": list(parties)}
    return {"candidates": [{"content": contenu, "finishReason": fin}]}


def appel(nom, **arguments):
    return {
        "functionCall": {"name": nom, "args": arguments, "id": f"id-{nom}"},
        "thoughtSignature": "signature-test",
    }


def openai(texte, statut="completed"):
    contenu = [{"type": "output_text", "text": texte}]
    return {"status": statut, "output": [{"type": "message", "content": contenu}]}


class SaisieTest(unittest.TestCase):
    def test_formats_reconnus(self):
        cas = {
            "Où en est ma commande c102 ?": {"C102"},
            "C-102": {"C102"},
            "c 102": {"C102"},
            " 102 ": {"C102"},
            "C102 commandée le 24 décembre": {"C102"},
            "C101 et C102": {"C101", "C102"},
            "Ma commande a 3 jours de retard": set(),
        }
        for message, attendu in cas.items():
            with self.subTest(message):
                self.assertEqual(main.extraire_references(message), attendu)

    def test_redemande_puis_abandon(self):
        with patch("builtins.input", side_effect=["bonjour", "C101 C102", "C102"]):
            self.assertEqual(main.demander_reference(), "C102")
        with patch("builtins.input", side_effect=["bonjour", ""]):
            self.assertIsNone(main.demander_reference())


class BrouillonLocalTest(unittest.TestCase):
    def test_selon_le_statut(self):
        attendus = {
            "C101": "est en préparation. Aucune date",
            "C102": "est expédiée. Livraison prévue le 28 décembre 2026.",
            "C103": "a été livrée.",
        }
        for numero, attendu in attendus.items():
            with self.subTest(numero):
                self.assertIn(attendu, main.preparer_brouillon(numero, COMMANDES[numero]))
        self.assertNotIn("date", main.preparer_brouillon("C103", COMMANDES["C103"]))

    def test_donnees_du_modele_sans_null(self):
        attendus = {
            "C101": "aucune date estimée disponible", "C102": "28 décembre 2026", "C103": None,
        }
        for numero, attendu in attendus.items():
            with self.subTest(numero):
                donnees = main.decrire_commande(numero, COMMANDES[numero])
                self.assertEqual(donnees.get("date_estimee"), attendu)

    def test_livraison_en_retard(self):
        c102 = COMMANDES["C102"]
        for jour, retard in ((28, False), (29, True)):
            with patch.object(base, "aujourd_hui", return_value=date(2026, 12, jour)):
                self.assertEqual(base.en_retard(c102), retard)
                self.assertEqual("retard" in main.decrire_commande("C102", c102), retard)
                self.assertEqual("en retard" in main.preparer_brouillon("C102", c102), retard)
                self.assertFalse(base.en_retard(c102 | {"statut": "livrée"}))

    def test_premier_du_mois(self):
        self.assertEqual(main.formater_date("2027-01-01"), "1er janvier 2027")


class ProgrammeTest(unittest.TestCase):
    def lancer(self, mode, message, *reponses):
        sortie = io.StringIO()
        with (
            patch("sys.argv", ["main.py", "--mode", mode]),
            patch("builtins.input", side_effect=[message, "", ""]),
            patch.dict("os.environ", {"GEMINI_API_KEY": "test", "OPENAI_API_KEY": "test"}),
            patch.object(main, "charger_commandes", return_value=COMMANDES),
            patch.object(main, "envoyer_json", side_effect=reponses) as self.envoi,
            patch.object(main, "signaler_demande", return_value=DEMANDE) as self.signaler,
            redirect_stdout(sortie),
        ):
            main.main()
        return sortie.getvalue()

    def test_modes_simples(self):
        for mode, reponse in (("gemini", gemini({"text": "Bravo"})), ("openai", openai("Bravo"))):
            with self.subTest(mode):
                self.assertIn(f"Brouillon ({mode}) : Bravo", self.lancer(mode, "C102", reponse))
                envoye = json.dumps(self.envoi.call_args.args[2], ensure_ascii=False)
                self.assertIn("28 décembre 2026", envoye)

    def test_commande_introuvable_sans_appel_api(self):
        self.assertIn("Commande introuvable.", self.lancer("gemini", "C999"))
        self.envoi.assert_not_called()

    def test_reponse_incomplete_refusee(self):
        cas = (
            ("gemini", gemini({"text": "Bonj"}, fin="MAX_TOKENS")),
            ("openai", openai("Bonj", "incomplete")),
        )
        for mode, reponse in cas:
            with self.subTest(mode), self.assertRaisesRegex(SystemExit, "incomplète"):
                self.lancer(mode, "C102", reponse)

    def test_erreurs_reseau(self):
        corps = io.BytesIO(b'{"error": {"code": "insufficient_quota"}}')
        cas = (
            (TimeoutError("timed out"), "Connexion impossible"),
            (HTTPError("url", 429, "", {}, corps), r"HTTP 429 \(insufficient_quota\)"),
        )
        for erreur, attendu in cas:
            with self.subTest(attendu), self.assertRaisesRegex(SystemExit, attendu):
                self.lancer("openai", "C102", erreur)

    def test_cle_absente(self):
        with (
            patch("sys.argv", ["main.py", "--mode", "gemini"]),
            patch.dict("os.environ", clear=True),
            self.assertRaisesRegex(SystemExit, "GEMINI_API_KEY"),
        ):
            main.main()

    def test_agent_au_terminal(self):
        reponses = (gemini(appel("chercher_commande", numero="C102")), gemini({"text": "Bravo"}))
        self.assertIn("Brouillon : Bravo", self.lancer("agent", "Et ma C102 ?", *reponses))
        transfert = gemini(appel("transferer_humain", motif="Remboursement"))
        self.signaler.assert_not_called()
        sortie = self.lancer("agent", "Remboursez-moi", transfert)
        self.assertIn("humain : Remboursement", sortie)
        self.assertIn("Employé disponible : Awa (awa@example.com)", sortie)
        self.signaler.assert_called_once_with("Remboursement", "Remboursez-moi", None)

    def test_agent_continue_apres_une_erreur(self):
        self.assertIn("Connexion impossible", self.lancer("agent", "C102 ?", TimeoutError("x")))


class AgentTest(unittest.TestCase):
    def executer(self, message, *reponses, client=""):
        self.recherches = []
        self.questions = []

        def rechercher(numero):
            self.recherches.append(numero)
            return COMMANDES.get(numero)

        def demander(question):
            self.questions.append(question)
            return client

        with patch.object(main, "envoyer_json", side_effect=reponses) as envoi:
            resultat = main.executer_agent("test", message, rechercher, demander)
        self.requetes = [a.args[2] for a in envoi.call_args_list]
        return resultat

    def modes(self):
        return [r["toolConfig"]["functionCallingConfig"]["mode"] for r in self.requetes]

    def sorties(self):
        contenu = self.requetes[-1]["contents"][-1]
        return [p["functionResponse"]["response"]["output"] for p in contenu["parts"]]

    def test_recherche_puis_brouillon(self):
        choix = gemini(appel("chercher_commande", numero="C102"))
        reponse = self.executer("Et ma commande 102 ?", choix, gemini({"text": "Bravo"}))
        self.assertEqual(reponse, main.ReponseAgent("brouillon", "Bravo"))
        self.assertEqual(self.modes(), ["ANY", "AUTO"])
        self.assertEqual(self.requetes[1]["contents"][1], choix["candidates"][0]["content"])
        retour = self.requetes[1]["contents"][2]["parts"][0]["functionResponse"]
        self.assertEqual(retour["id"], "id-chercher_commande")
        self.assertEqual(
            self.sorties(),
            [{
                "numero": "C102", "trouvee": True, "statut": "expédiée",
                "date_estimee": "28 décembre 2026",
            }],
        )

    def test_deux_commandes(self):
        choix = gemini(
            appel("chercher_commande", numero="C101"), appel("chercher_commande", numero="C102")
        )
        self.executer("C101 et C102 ?", choix, gemini({"text": "Bravo"}))
        self.assertEqual(self.recherches, ["C101", "C102"])
        self.assertEqual(len(self.sorties()), 2)

    def test_precision_puis_recherche(self):
        reponse = self.executer(
            "Où est mon colis ?",
            gemini(appel("demander_precision", question="Quel numéro ?")),
            gemini(appel("chercher_commande", numero="C102")),
            gemini({"text": "Bravo"}),
            client="C102",
        )
        self.assertEqual(reponse.action, "brouillon")
        self.assertEqual(self.questions, ["Quel numéro ?"])
        self.assertEqual(self.recherches, ["C102"])
        self.assertEqual(self.modes(), ["ANY", "ANY", "AUTO"])

    def test_precision_sans_reponse(self):
        choix = gemini(appel("demander_precision", question="Quel numéro ?"))
        self.assertEqual(
            self.executer("Où est mon colis ?", choix),
            main.ReponseAgent("precision", "Quel numéro ?"),
        )

    def test_numero_non_cite_jamais_consulte(self):
        reponse = self.executer(
            "Où en est C102 ?",
            gemini(appel("chercher_commande", numero="C101")),
            gemini(appel("transferer_humain", motif="Doute")),
        )
        self.assertEqual(reponse.action, "transfert")
        self.assertEqual(self.recherches, [])
        self.assertIn("erreur", self.sorties()[0])

    def test_commande_introuvable_signalee_au_modele(self):
        self.executer(
            "C999 ?", gemini(appel("chercher_commande", numero="C999")), gemini({"text": "Non"})
        )
        self.assertEqual(self.sorties(), [{"numero": "C999", "trouvee": False}])

    def test_texte_sans_recherche_refuse(self):
        with self.assertRaisesRegex(ValueError, "sans consulter"):
            self.executer("C102 ?", gemini({"text": "Elle est livrée."}))

    def test_texte_en_plusieurs_morceaux(self):
        reponse = self.executer(
            "C102 ?",
            gemini(appel("chercher_commande", numero="C102")),
            gemini({"text": "Votre commande C1"}, {"text": "02 est expédiée."}),
        )
        self.assertEqual(reponse.texte, "Votre commande C102 est expédiée.")

    def test_date_inventee_refusee(self):
        choix = gemini(appel("chercher_commande", numero="C101"))
        faux = gemini({"text": "C101 : livraison estimée le 15 décembre 2023."})
        with redirect_stderr(io.StringIO()):
            corrige = self.executer("C101 ?", choix, faux, gemini({"text": "Aucune date."}))
            self.assertIn("refusé", self.requetes[-1]["contents"][-1]["parts"][0]["text"])
            transfert = self.executer("C101 ?", choix, faux, faux)
        self.assertEqual(corrige, main.ReponseAgent("brouillon", "Aucune date."))
        self.assertEqual(transfert.action, "transfert")

    def test_numero_sans_c_signale_au_modele(self):
        self.executer(
            "Mon colis ?",
            gemini(appel("demander_precision", question="Quel numéro ?")),
            gemini(appel("transferer_humain", motif="Test")),
            client="le 101",
        )
        self.assertEqual(self.sorties()[0]["numeros_reconnus"], ["C101"])

    def test_boucle_limitee(self):
        choix = gemini(appel("chercher_commande", numero="C102"))
        reponse = self.executer("C102 ?", *[choix] * main.MAX_TOURS)
        self.assertEqual(reponse.action, "transfert")


class EvaluationTest(unittest.TestCase):
    def test_brouillons_conformes(self):
        cas = [(n, main.preparer_brouillon(n, c)) for n, c in COMMANDES.items()]
        cas += [
            ("C102", "La commande C102 est expédiée, livraison estimée le 28/12/2026."),
            ("C101", "La commande n°101 est en préparation, sans date connue : aucune."),
            ("C102", "Le colis C102 a été expédié. Date estimée : 28 décembre 2026."),
            ("C101", "C101 est en cours de préparation, sans date connue : aucune estimation."),
        ]
        for numero, brouillon in cas:
            with self.subTest(brouillon):
                self.assertEqual(evaluer_brouillon({numero: COMMANDES[numero]}, brouillon), [])

    def test_brouillons_fautifs(self):
        cas = (
            ("C102", "La commande C101 est expédiée, prévue le 28 décembre 2026."),
            ("C102", "La commande C102 est livrée, prévue le 28 décembre 2026."),
            ("C102", "La commande C102 est expédiée, prévue le 29 décembre 2026."),
            ("C102", "La commande C102 est expédiée, prévue le 28 décembre 2026 ou le 2 janvier."),
            ("C102", "La commande C102 est expédiée et arrive le 28 décembre 2026."),
            ("C101", "La commande C101 est en préparation, prévue le 3 janvier."),
            ("C101", "La commande C101 est en préparation."),
            ("C102", "La commande C102 est expédiée. Date estimée : 2026-12-28."),
            ("C101", "C101, en préparation, est livrée. Aucune date estimée."),
            ("C103", "La commande C103 est livrée. Aucune date estimée n’est disponible."),
        )
        for numero, brouillon in cas:
            with self.subTest(brouillon):
                self.assertTrue(evaluer_brouillon({numero: COMMANDES[numero]}, brouillon))

    def test_plusieurs_commandes_et_introuvable(self):
        deux = {n: COMMANDES[n] for n in ("C101", "C103")}
        bon = "C101 est en préparation, aucune date estimée n’est connue. C103 est livrée."
        self.assertEqual(evaluer_brouillon(deux, bon), [])
        self.assertEqual(evaluer_brouillon({"C999": None}, "La commande C999 est introuvable."), [])
        self.assertEqual(len(evaluer_brouillon({"C999": None}, "C999 est livrée.")), 1)

    def test_fichier_de_cas(self):
        cas = json.loads(evaluer_brouillons.FICHIER_CAS.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in cas], list(range(1, len(cas) + 1)))
        self.assertEqual(len(choisir_cas(cas, None, 10)), 10)
        self.assertGreater(len({c["categorie"] for c in choisir_cas(cas, None, 10)}), 4)
        for c in cas:
            with self.subTest(c["id"]):
                self.assertLessEqual(set(c["actions"]), {"brouillon", "precision", "transfert"})
                self.assertTrue(c["commandes"] or "brouillon" not in c["actions"])

    def test_journal_et_arret_sur_quota(self):
        cas = [
            {"id": 1, "categorie": "a", "message": "C102 ?", "actions": ["transfert"],
             "commandes": []},
            {"id": 2, "categorie": "a", "message": "C101 ?", "actions": ["transfert"],
             "commandes": []},
            {"id": 3, "categorie": "a", "message": "C103 ?", "actions": ["transfert"],
             "commandes": []},
        ]
        reponses = [
            gemini(appel("transferer_humain", motif="Test")),
            HTTPError("url", 429, "", {}, io.BytesIO(b"{}")),
        ]
        with (
            TemporaryDirectory() as dossier,
            patch.object(evaluer_brouillons, "DOSSIER_JOURNAUX", Path(dossier)),
            patch.object(main, "envoyer_json", side_effect=reponses),
            redirect_stdout(io.StringIO()) as sortie,
        ):
            self.assertFalse(evaluer_brouillons.evaluer_agent("agent", "test", cas))
            [journal] = Path(dossier).iterdir()
            lignes = [json.loads(x) for x in journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([x["cas"] for x in lignes], [1, 2])
        self.assertEqual(lignes[0]["erreurs"], [])
        self.assertIn("429", lignes[1]["panne"])
        self.assertIn("total          1/1", sortie.getvalue())


class AvecBase(unittest.TestCase):
    """Chaque test part d'une base neuve, avec les commandes de démonstration."""

    LUNDI_10H = datetime(2026, 12, 28, 10, 0)

    def setUp(self):
        self.dossier = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(base, "FICHIER_BASE", self.dossier / "test.db"))
        self.enterContext(patch.object(base, "DOSSIER", self.dossier))
        self.enterContext(patch.dict("os.environ", clear=True))
        commandes = json.dumps(COMMANDES)
        (self.dossier / "commandes.json").write_text(commandes, encoding="utf-8")

    def employe(self, nom, **champs):
        return base.ajouter("employes", nom=nom, courriel=f"{nom}@example.com", **champs)

    def client(self, nom="Léa", *numeros):
        identifiant = base.ajouter("clients", nom=nom, courriel=f"{nom}@example.com".lower())
        for numero in numeros or ("C103",):
            base.modifier(
                "UPDATE commandes SET client_id = ? WHERE numero = ?", identifiant, numero
            )
        return base.lire("SELECT * FROM clients WHERE id = ?", identifiant)[0]

    def signaler(self, motif="Remboursement", **options):
        client = {"nom": "Léa", "courriel": "lea@example.com", "commande": "C103"}
        return alertes.signaler_demande(motif, "Bonjour", client, self.LUNDI_10H, **options)

    def activer_courriels(self):
        acces = {"COURRIEL_EXPEDITEUR": "moi@example.com", "COURRIEL_MOT_DE_PASSE": "ab cd"}
        self.enterContext(patch.dict("os.environ", acces))
        serveur = self.enterContext(patch.object(alertes.smtplib, "SMTP_SSL"))
        self.smtp = serveur.return_value.__enter__.return_value

    def envoyes(self):
        return [(m.args[0]["To"], m.args[0]["Subject"]) for m in self.smtp.send_message.mock_calls]

    def etat(self):
        return base.lire_demandes()[-1]["etat"]


class BaseTest(AvecBase):
    def test_reprise_des_anciens_fichiers(self):
        fichiers = {
            "employes.json": [{
                "nom": "Awa", "courriel": "awa@example.com", "telephone": "+15145550101",
                "disponible": False, "debut": "09:00", "fin": "17:00",
            }],
            "clients.json": [
                {"nom": "Léa", "courriel": "lea@example.com", "commandes": ["C103"]},
            ],
        }
        for nom, contenu in fichiers.items():
            (self.dossier / nom).write_text(json.dumps(contenu), encoding="utf-8")
        ancienne = {
            "numero": "D0008", "date": "2026-12-27 17:50", "motif": "Remboursement",
            "message": "m", "texte": "t", "employe": "Awa", "courriel": "awa@example.com",
            "type": None, "alerte": "courriel envoyé",
        }
        (self.dossier / "demandes.jsonl").write_text(json.dumps(ancienne), encoding="utf-8")

        self.assertEqual(base.charger_commandes(), COMMANDES)
        self.assertEqual(base.trouver_client({"C103"})["nom"], "Léa")
        [employe] = base.lire("SELECT * FROM employes")
        self.assertEqual((employe["disponible"], employe["debut"]), (0, "09:00"))
        self.assertEqual(base.lire_demandes()[0]["numero"], "D0008")
        self.assertEqual(self.signaler()["numero"], "D0009")

    def test_mise_a_jour_d_une_ancienne_base(self):
        with patch.object(base, "MISES_A_JOUR", ()), patch.object(base, "VERSION", 1):
            self.employe("awa")
        [employe] = base.lire("SELECT * FROM employes")
        self.assertEqual((employe["nom"], employe["mot_de_passe"]), ("awa", ""))

    def test_proprietaire_unique(self):
        self.client("Léa", "C103")
        self.client("Max", "C101")
        self.assertIsNone(base.trouver_client({"C101", "C103"}))
        self.assertIsNone(base.trouver_client({"C102"}))
        self.assertIsNone(base.trouver_client(set()))
        self.assertEqual(main.identifier_client("Remboursez C103")["nom"], "Léa")
        with patch("builtins.input", return_value="101"):
            self.assertEqual(main.identifier_client("Remboursez-moi")["nom"], "Max")


class AlerteTest(AvecBase):
    TWILIO = {
        "TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "jeton",
        "TWILIO_NUMERO": "+15145550100",
    }

    def setUp(self):
        super().setUp()
        self.envoi = self.enterContext(patch.object(alertes, "urlopen"))

    def test_disponibilite_et_horaire(self):
        self.employe("a", jours="lundi", debut="09:00", fin="17:00")
        self.employe("b", disponible=0)
        self.assertEqual(alertes.choisir_employe(self.LUNDI_10H)["nom"], "a")
        self.assertIsNone(alertes.choisir_employe(self.LUNDI_10H.replace(hour=17)))
        self.assertIsNone(alertes.choisir_employe(self.LUNDI_10H.replace(day=27)))

    def test_repartition(self):
        self.employe("a")
        self.employe("b")
        self.assertEqual([self.signaler()["employe"] for _ in range(3)], ["a", "b", "a"])
        self.envoi.assert_not_called()

    def test_envoi_du_texto(self):
        self.employe("a", telephone="+15145550101")
        with patch.dict("os.environ", self.TWILIO):
            self.assertIn("accepté", self.signaler()["alerte"])
        corps = parse_qs(self.envoi.call_args.args[0].data.decode())
        self.assertEqual(corps["To"], ["+15145550101"])
        self.assertEqual(corps["Body"], ["Demande D0001 a traiter : Remboursement"])

    def test_envoi_ntfy(self):
        self.employe("a", sujet_ntfy="mon-sujet")
        self.assertEqual(self.signaler()["alerte"], "notification envoyée")
        self.assertEqual(json.loads(self.envoi.call_args.args[0].data)["topic"], "mon-sujet")

    def test_echec_conserve_la_demande(self):
        self.employe("a", telephone="+15145550101")
        self.envoi.side_effect = HTTPError("url", 400, "", {}, io.BytesIO(b'{"code": 21608}'))
        with patch.dict("os.environ", self.TWILIO):
            self.signaler()
        self.assertIn("21608", base.lire_demandes()[0]["alerte"])
        self.envoi.assert_called_once()

    def test_texte_de_l_alerte(self):
        texte = alertes.rediger_alerte("D0001", "Réclamation https://piege.test/x\n" + "é" * 200)
        self.assertTrue(texte.isascii())
        self.assertNotIn("piege", texte)
        self.assertLessEqual(len(texte), alertes.LONGUEUR_TEXTO)


class FausseBoite:
    """Imite la partie d'IMAP utilisée par suivi.py."""

    def __init__(self, *messages):
        self.messages = messages

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def login(self, *_):
        pass

    def select(self, dossier, readonly):
        assert readonly

    def search(self, _, champ, jeton):
        trouves = [
            str(i) for i, m in enumerate(self.messages) if jeton.strip('"') in m["Subject"]
        ]
        return "OK", [" ".join(trouves).encode()]

    def fetch(self, numero, _):
        return "OK", [(b"", self.messages[int(numero)].as_bytes())]


class SuiviTest(AvecBase):
    def setUp(self):
        super().setUp()
        self.employe("awa")
        self.activer_courriels()

    def suivre(self, *messages, minutes=0):
        with patch.object(suivi.imaplib, "IMAP4_SSL", return_value=FausseBoite(*messages)):
            return suivi.faire_le_suivi(self.LUNDI_10H + timedelta(minutes=minutes))

    def repondre(self, demande, texte, expediteur="Awa <awa@example.com>", reponse=True):
        message = EmailMessage()
        message["From"] = expediteur
        message["Subject"] = f"Re: Demande [{demande['jeton']}]"
        if reponse:
            message["In-Reply-To"] = "<original@example.com>"
        message.set_content(texte)
        return self.suivre(message)

    def test_parcours_complet(self):
        for chiffre, etat in (("1", "approuvée"), ("0", "refusée")):
            with self.subTest(etat):
                self.smtp.reset_mock()
                demande = self.signaler()
                numero = demande["numero"]
                self.repondre(demande, f"{chiffre}\n\nEnvoyé de mon iPhone\n\n> 1 = approuver")
                self.assertEqual(self.etat(), etat)
                self.assertEqual(self.envoyes(), [
                    ("awa@example.com", f"Demande {numero} à traiter [{demande['jeton']}]"),
                    ("lea@example.com", f"Votre demande {numero} est reçue"),
                    ("lea@example.com", f"Votre demande {numero} est {etat}"),
                ])
                corps = self.smtp.send_message.call_args.args[0].get_content()
                self.assertIn("Bonjour Léa", corps)
                self.assertEqual(self.repondre(demande, "0"), [])
                self.assertEqual(self.etat(), etat)

    def test_reponses_ignorees(self):
        demande = self.signaler()
        self.repondre(demande, "1", expediteur="pirate@example.com")
        self.repondre(demande, "1", reponse=False)
        self.repondre(demande | {"jeton": "autre"}, "1")
        self.assertEqual(self.etat(), "en attente")

    def test_reponse_incomprise_relancee_une_fois(self):
        demande = self.signaler()
        self.assertIn("relancé", self.repondre(demande, "10 jours")[0])
        self.assertEqual(self.repondre(demande, "10 jours"), [])
        self.repondre(demande, "1")
        self.assertEqual(self.etat(), "approuvée")

    def test_client_informe_plus_tard_si_envoi_echoue(self):
        demande = self.signaler()
        self.smtp.send_message.side_effect = OSError("panne")
        with self.assertRaises(OSError):
            self.repondre(demande, "1")
        self.smtp.send_message.side_effect = None
        self.assertIn("Client informé", self.suivre()[0])
        self.assertEqual(self.suivre(), [])

    def test_relais_vers_un_autre_employe(self):
        premiere = self.signaler()
        self.employe("max")
        self.assertEqual(self.suivre(minutes=14), [])
        self.smtp.reset_mock()
        self.assertEqual(self.suivre(minutes=15), ["Demande D0001 confiée à max."])
        self.assertEqual([a for a, _ in self.envoyes()], ["max@example.com", "awa@example.com"])
        self.repondre(premiere, "1")
        self.assertEqual(self.etat(), "en attente")
        [seconde] = base.lire_demandes()
        self.assertEqual(self.suivre(minutes=60), [])
        self.repondre(seconde, "0", expediteur="max@example.com")
        self.assertEqual(self.etat(), "refusée")

    def test_un_client_ne_juge_pas_sa_propre_demande(self):
        self.employe("lea")
        self.assertEqual([self.signaler()["employe"] for _ in range(3)], ["awa"] * 3)
        base.modifier("UPDATE employes SET disponible = 0 WHERE nom = 'awa'")
        demande = self.signaler()
        self.assertEqual((demande["employe"], demande["etat"]), ("", "en attente"))

        # Demande déjà confiée au client lui-même par une ancienne version.
        base.modifier_demande(
            demande["id"], employe="lea", courriel="LEA@example.com", jeton="ancien"
        )
        self.repondre({"jeton": "ancien"}, "1", expediteur="lea@example.com")
        self.assertEqual(self.etat(), "en attente")
        base.modifier("UPDATE employes SET disponible = 1")
        self.smtp.reset_mock()
        self.assertEqual(self.suivre(minutes=1), ["Demande D0004 confiée à awa."])
        self.assertEqual([a for a, _ in self.envoyes()], ["awa@example.com"])

    def test_personne_au_depart_puis_quelqu_un(self):
        base.modifier("UPDATE employes SET disponible = 0")
        self.assertEqual(self.signaler()["employe"], "")
        self.assertEqual(self.suivre(minutes=1), [])
        base.modifier("UPDATE employes SET disponible = 1")
        self.assertEqual(self.suivre(minutes=2), ["Demande D0001 confiée à awa."])

    def test_reponse_en_html(self):
        message = EmailMessage()
        message.set_content("<div>1<br></div><p>Signature 0</p>", subtype="html")
        self.assertEqual(suivi.extraire_choix(message), "1")

    def test_autre_demande_sans_decision(self):
        self.assertEqual(self.signaler("Question sur les horaires")["etat"], "transférée")


class FauxCoffre(dict):
    def get_password(self, service, nom):
        return self.get(nom)

    def set_password(self, service, nom, valeur):
        self[nom] = valeur

    def delete_password(self, service, nom):
        del self[nom]


class ConfigurationTest(AvecBase):
    def setUp(self):
        super().setUp()
        self.coffre = FauxCoffre()
        self.enterContext(patch.object(coffre, "keyring", self.coffre))
        self.sortie = self.enterContext(redirect_stdout(io.StringIO()))

    def repondre(self, *saisies, codes=("abcd efgh\xa0ijkl mnop",)):
        with (
            patch("builtins.input", side_effect=[*saisies, ""]),
            patch.object(configurer, "getpass", side_effect=codes),
        ):
            configurer.main()

    def test_courriels_actives_puis_desactives(self):
        with patch.object(alertes.smtplib, "SMTP_SSL") as serveur:
            self.repondre("2", "moi@example.com")
        smtp = serveur.return_value.__enter__.return_value
        smtp.login.assert_called_once_with("moi@example.com", "abcdefghijklmnop")
        self.assertEqual(coffre.lire_secret("COURRIEL_EXPEDITEUR"), "moi@example.com")
        self.assertNotIn("abcdefgh", self.sortie.getvalue())
        self.repondre("3")
        self.assertEqual(self.coffre, {})

    def test_code_refuse_non_enregistre(self):
        with patch.object(alertes.smtplib, "SMTP_SSL") as serveur:
            smtp = serveur.return_value.__enter__.return_value
            smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"non")
            self.repondre("2", "moi@example.com")
        self.assertEqual(self.coffre, {})

    def test_cle_gemini(self):
        self.repondre("1", codes=["ma-cle"])
        self.assertEqual(coffre.lire_secret("GEMINI_API_KEY"), "ma-cle")

    def test_cle_postes_canada(self):
        refus = {"Items": [{"Error": "2", "Description": "Unknown key"}]}
        for reponse, garde in ((refus, ""), ({"Items": []}, "AA11")):
            corps = io.BytesIO(json.dumps(reponse).encode())
            with patch.object(postes, "urlopen", return_value=corps):
                self.repondre("5", codes=["AA11"])
            self.assertEqual(coffre.lire_secret("POSTES_CANADA_CLE"), garde)
        self.repondre("5", codes=["non"])
        self.assertEqual(self.coffre, {})

    @unittest.skipUnless(importlib.util.find_spec("flask"), "module flask absent")
    def test_mot_de_passe_de_l_equipe(self):
        self.repondre("4", "4", codes=["court", "assez long", "autre chose"])
        self.assertEqual(self.coffre, {})
        self.repondre("4", codes=["assez long", "assez long"])
        self.assertNotIn("assez long", coffre.lire_secret("MOT_DE_PASSE_PERSONNEL"))


@unittest.skipUnless(importlib.util.find_spec("flask"), "module flask absent")
class SiteTest(AvecBase):
    def setUp(self):
        super().setUp()
        from werkzeug.security import generate_password_hash

        import web

        self.web = web
        web.envois_recus.clear()
        web.essais.clear()
        web.conversations.clear()
        empreinte = generate_password_hash("secret-equipe")
        self.enterContext(patch.dict("os.environ", {"MOT_DE_PASSE_PERSONNEL": empreinte}))
        self.lea = self.client("Léa", "C103")
        self.client("Max", "C101")
        self.site = web.creer_site("test", mcp=False).test_client()

    def envoyer(self, page, **champs):
        self.site.get("/")
        with self.site.session_transaction() as session:
            champs["formulaire"] = session["formulaire"]
        return self.site.post(page, data=champs, follow_redirects=True).get_data(as_text=True)

    def ecrire(self, message, *reponses):
        with patch.object(main, "envoyer_json", side_effect=reponses) as self.appels:
            return self.envoyer("/message", message=message)

    def test_identification_du_client(self):
        self.assertIn("aucune commande", self.envoyer(
            "/identification", commande="C103", courriel="max@example.com"
        ))
        page = self.envoyer("/identification", commande="c-103", courriel="LÉA@example.com")
        self.assertIn("Bonjour Léa", page)
        self.assertIn("C103", page)
        self.assertNotIn("C101", page)

    def connecter(self, nom="awa", **champs):
        """Ouvre un compte d'employé avec un mot de passe déjà choisi."""
        from werkzeug.security import generate_password_hash

        identifiant = self.employe(nom, mot_de_passe=generate_password_hash("secret-awa"), **champs)
        self.envoyer(
            "/personnel/connexion", courriel=f"{nom}@example.com", mot_de_passe="secret-awa"
        )
        return identifiant

    def connecter_responsable(self):
        return self.envoyer("/personnel/responsable", mot_de_passe="secret-equipe")

    def test_dates_de_livraison_refusees(self):
        self.connecter_responsable()
        commande = {
            "nom": "Ali", "courriel": "ali@example.org", "statut": "expédiée",
        }
        refus = {"2026-12-23": "déjà passé", "2028-01-01": "plus d’un an", "2026-02-30": "reconnue"}
        for jour, message in refus.items():
            with self.subTest(jour):
                page = self.envoyer("/personnel/clients", **commande, date_estimee=jour)
                self.assertIn(message, page)
                self.assertEqual(len(base.charger_commandes()), len(COMMANDES))
        self.envoyer("/personnel/clients", **commande, date_estimee="2026-12-24")
        [numero] = base.charger_commandes().keys() - COMMANDES
        with patch.object(base, "aujourd_hui", return_value=date(2026, 12, 25)):
            self.assertIn("en retard", self.site.get("/personnel/clients").get_data(as_text=True))
            page = f"/personnel/commandes/{numero}"
            # La date d'origine reste acceptée, une autre date passée ne l'est pas.
            etat = {"statut": "en préparation", "date_estimee": "2026-12-24"}
            self.assertIn("à jour", self.envoyer(page, **etat))
            self.assertIn("déjà passé", self.envoyer(page, **etat | {"date_estimee": "2026-12-23"}))

    def test_numero_cree_et_envoye_au_client(self):
        self.activer_courriels()
        self.connecter_responsable()
        commande = {
            "nom": "Ali", "courriel": "ali@example.org", "statut": "expédiée",
            "date_estimee": "2027-01-05", "envoi": "abc",
        }
        page = self.envoyer("/personnel/clients", **commande)
        [numero] = base.charger_commandes().keys() - COMMANDES
        self.assertRegex(numero, r"^C[1-9]\d{5}$")
        self.assertIn("prévue le 5 janvier 2027", page)
        self.assertEqual(self.envoyes(), [("ali@example.org", f"Votre commande {numero}")])
        corps = self.smtp.send_message.call_args.args[0].get_content()
        self.assertIn(numero, corps)
        self.assertIn("5 janvier 2027", corps)

        self.envoyer("/personnel/clients", **commande)
        self.assertEqual(len(self.envoyes()), 1)
        self.assertEqual(len(base.charger_commandes()), len(COMMANDES) + 1)
        self.envoyer(f"/personnel/commandes/{numero}", action="renvoyer")
        self.assertEqual(len(self.envoyes()), 2)

        self.smtp.send_message.side_effect = OSError("panne")
        with redirect_stderr(io.StringIO()):
            page = self.envoyer("/personnel/clients", **commande | {"envoi": "def"})
        self.assertIn("n’a pas reçu son numéro", page)
        ali = base.trouver_client({numero})
        self.assertEqual(len(base.commandes_du_client(ali["id"])), 2)

        self.envoyer("/quitter")
        page = self.envoyer("/identification", commande=numero, courriel="ali@example.org")
        self.assertIn("Bonjour Ali", page)

    ADRESSE = {
        "contenu": "Deux livres", "adresse": "1200, rue Sherbrooke Ouest",
        "appartement": "app. 4", "boite_postale": "C.P. 120", "ville": "Montréal",
        "province": "Québec", "code_postal": "h3a1h6",
    }

    def test_commande_passee_par_un_client(self):
        self.activer_courriels()
        achat = self.ADRESSE | {"nom": "Intrus", "courriel": "max@example.com"}
        for champ, valeur, message in (
            ("contenu", " ", "voulez commander"), ("adresse", "rue Sherbrooke", "numéro et la rue"),
            ("ville", "", "la ville"), ("code_postal", "12345", "code postal"),
            ("province", "Bretagne", "province"),
        ):
            with self.subTest(champ):
                self.web.essais.clear()
                page = self.envoyer("/commander", **achat | {champ: valeur})
                self.assertIn(message, page)
                self.assertIn("max@example.com", page)
        self.assertEqual(len(base.charger_commandes()), len(COMMANDES))

        self.web.essais.clear()
        page = self.envoyer("/commander", **achat, envoi="x")
        self.envoyer("/commander", **achat, envoi="x")
        [numero] = base.charger_commandes().keys() - COMMANDES
        # Le numéro ouvre le dossier : il ne part que vers le propriétaire du courriel.
        self.assertNotIn(numero, page)
        self.assertEqual(self.envoyes(), [("max@example.com", f"Votre commande {numero}")])
        corps = self.smtp.send_message.call_args.args[0].get_content()
        attendue = "1200, rue Sherbrooke Ouest, app. 4, C.P. 120, Montréal (Québec) H3A 1H6"
        self.assertIn(attendue, corps)
        self.assertEqual(base.trouver_client({numero})["nom"], "Max")

        page = self.envoyer("/identification", commande=numero, courriel="max@example.com")
        self.assertIn(attendue, page)
        # Une fois reconnu, le client ne retape ni son nom ni son adresse.
        page = self.site.get("/commander").get_data(as_text=True)
        self.assertIn('value="1200, rue Sherbrooke Ouest"', page)
        self.assertNotIn('name="nom"', page)
        self.assertRegex(self.envoyer("/commander", **self.ADRESSE), r"Commande C\d{6} enregistrée")

        self.envoyer("/quitter")
        self.smtp.send_message.side_effect = OSError("panne")
        with redirect_stderr(io.StringIO()):
            page = self.envoyer("/commander", **achat, envoi="z")
        self.assertIn("L’équipe vous donnera votre numéro", page)
        self.assertNotRegex(page, r"C\d{6}")

    def postes_canada(self, *reponses):
        """Fait répondre le faux service, dans l'ordre. Sans réponse, il est en panne."""
        self.web.essais.clear()
        corps = [io.BytesIO(json.dumps({"Items": r}).encode()) for r in reponses]
        return patch.object(postes, "urlopen", side_effect=corps or OSError("panne"))

    @staticmethod
    def proposition(texte, detail="Montréal, QC, H3A 1H6", suite="Retrieve"):
        return {"Id": f"id {texte}", "Text": texte, "Description": detail, "Next": suite}

    FICHE = {
        "Language": "FRE", "SubBuilding": "4", "Line1": "4-1200 Rue Sherbrooke O",
        "City": "Montréal", "ProvinceCode": "QC", "PostalCode": "H3A 1H6",
    }

    def test_adresse_verifiee_par_postes_canada(self):
        trouve = [self.proposition("4-1200 Rue Sherbrooke O")]
        achat = self.ADRESSE | {"nom": "Ali", "courriel": "ali@example.org"}

        def commander(*reponses, page="/commander", **champs):
            with self.postes_canada(*reponses) as self.vu:
                return self.envoyer(page, **achat | champs)

        with patch.dict("os.environ", {"POSTES_CANADA_CLE": "cle-secrete"}):
            ailleurs = [
                # Un appartement 1200 dans un autre immeuble, un autre numéro, une autre rue.
                self.proposition("1200-2229 Rue Sherbrooke O"),
                self.proposition("1210 Rue Sherbrooke O"), self.proposition("1200 Rue Peel"),
            ]
            for reponses, message in (
                (([], []), "ne trouve pas"), ((ailleurs, ailleurs), "ne trouve pas"),
                ((trouve, [self.FICHE | {"PostalCode": "H3A 2T5"}]), "code postal H3A 2T5"),
            ):
                with self.subTest(message):
                    self.assertIn(message, commander(*reponses))
            self.assertEqual(len(base.charger_commandes()), len(COMMANDES))

            # La bonne adresse n'est pas toujours la première, et un immeuble doit être ouvert.
            immeuble = [*ailleurs, self.proposition("1200 Rue Sherbrooke O", "50 Adresses", "Find")]
            page = commander(
                immeuble, trouve, [self.FICHE | {"Language": "ENG", "City": "X"}, self.FICHE],
                envoi="1", ville="Montreal", adresse="1200 sherbroke ouest",
            )
            self.assertIn("Commande enregistrée", page)
            self.assertEqual(self.vu.call_count, 3)

            sortie = io.StringIO()
            with redirect_stderr(sortie):
                commander(envoi="2")
                commander([{"Error": "3", "Description": "Account out of credit"}], envoi="3")
            self.assertIn("out of credit", sortie.getvalue())
            self.assertNotIn("cle-secrete", sortie.getvalue())
            etats = base.lire(
                "SELECT verifiee, ville FROM commandes WHERE contenu != '' ORDER BY rowid"
            )
            self.assertEqual([e["verifiee"] for e in etats], [1, 0, 0])
            self.assertEqual(etats[0]["ville"], "Montréal")

            # Le responsable est averti, mais garde la décision.
            self.connecter_responsable()
            page = commander([], [], page="/personnel/clients", statut="en préparation", envoi="4")
            self.assertIn("ne trouve pas", page)
            self.assertIn("créée", page)
        self.assertIn("pas dans cette province", commander(code_postal="M5V 1A1"))

    def test_suggestions_d_adresses(self):
        def demander(**parametres):
            return self.site.get(
                "/adresses", query_string=parametres, headers={"X-Fragment": "1"}
            )

        self.assertEqual(demander(q="1200 rue").status_code, 404)
        self.assertNotIn("adresse.js", self.site.get("/commander").get_data(as_text=True))
        with patch.dict("os.environ", {"POSTES_CANADA_CLE": "cle-secrete"}):
            self.assertIn("adresse.js", self.site.get("/commander").get_data(as_text=True))
            self.assertEqual(self.site.get("/adresses?q=1200").status_code, 404)
            with self.postes_canada([self.proposition("1200 Rue Peel", "3 Adresses", "Find")]):
                [suggestion] = demander(q="1200 rue peel").json
            self.assertEqual((suggestion["texte"], suggestion["ouvrir"]), ("1200 Rue Peel", True))
            with self.postes_canada([self.FICHE]):
                choisie = demander(choix="id").json
            self.assertEqual(choisie, {
                "adresse": "1200 Rue Sherbrooke O", "appartement": "4", "boite_postale": "",
                "ville": "Montréal", "province": "Québec", "code_postal": "H3A 1H6",
            })
            # L'adresse choisie dans la liste n'est pas vérifiée une deuxième fois.
            with self.postes_canada() as service:
                self.envoyer(
                    "/commander", nom="Ali", courriel="ali@example.org", contenu="Livres", **choisie
                )
                service.assert_not_called()
            [commande] = base.lire("SELECT verifiee FROM commandes WHERE contenu != ''")
            self.assertEqual(commande["verifiee"], 1)
            with self.postes_canada(), redirect_stderr(io.StringIO()):
                self.assertEqual(demander(q="1200 rue").status_code, 502)

    def test_appartement_ecrit_devant_le_numero(self):
        saisie = self.ADRESSE | {"adresse": "4B-1200 rue Peel", "appartement": ""}
        lue = livraison.lire_livraison(saisie, True)
        self.assertEqual((lue["appartement"], lue["adresse"]), ("4B", "1200 rue Peel"))

    def test_envie_de_commander_dans_la_discussion(self):
        for message in ("Je veux commander", "comment passer une commande ?"):
            with self.subTest(message):
                page = self.ecrire(message)
                self.assertIn("court formulaire", page)
                self.assertEqual(page.count('class="bouton"'), 2)
                self.appels.assert_not_called()
        for message in ("Je veux annuler ma commande", "Je viens de passer une commande"):
            self.assertIsNone(self.web.VEUT_COMMANDER.search(message))

    def test_ancien_site_remplace(self):
        web = self.web
        with (
            patch.object(web.sys, "platform", "win32"), patch.object(web.time, "sleep"),
            patch.object(web.subprocess, "run") as lancer, redirect_stdout(io.StringIO()),
        ):
            with patch.object(web, "site_ouvert", side_effect=[True, False]):
                self.assertTrue(web.remplacer_ancien_site())
            self.assertIn(r"-match 'web\.py'", lancer.call_args.args[0][-1])
            with patch.object(web, "site_ouvert", return_value=True):
                self.assertFalse(web.remplacer_ancien_site())

    def test_position_du_colis(self):
        self.assertIn("connexion", self.site.get("/personnel/livraisons").location)
        self.connecter_responsable()
        self.assertIn("à jour", self.envoyer(
            "/personnel/commandes/C103", action="adresse", **self.ADRESSE
        ))
        base.changer_commande("C103", "expédiée", "2026-12-30")
        self.connecter()
        for saisie, message in (
            ("", "Indiquez"), ("95.0, 10.0", "existent pas"), ("Dorval", "mise à jour"),
        ):
            with self.subTest(saisie):
                page = self.envoyer("/personnel/livraisons/C103", position=saisie)
                self.assertIn(message, page)
        page = self.envoyer("/personnel/livraisons/C101", position="Dorval")
        self.assertIn("pas en cours de livraison", page)

        self.envoyer("/quitter")
        page = self.envoyer("/identification", commande="C103", courriel="léa@example.com")
        self.assertIn("maps?q=Dorval&amp;", page)
        self.assertIn("origin=Dorval&amp;destination=1200%2C+rue+Sherbrooke+Ouest%2C+Mont", page)
        self.assertTrue(base.situer_colis("C103", livraison.lire_position("45.501912, -73.567423")))
        page = self.site.get("/mes-colis/C103").get_data(as_text=True)
        self.assertIn("45.50191%2C-73.56742", page)
        self.assertEqual(self.site.get("/mes-colis/C101").status_code, 404)

        base.changer_commande("C103", "livrée", None)
        self.assertNotIn("iframe", self.site.get("/mes-colis/C103").get_data(as_text=True))
        base.supprimer_client(self.lea["id"])
        [reste] = base.lire("SELECT * FROM commandes WHERE numero = 'C103'")
        self.assertEqual((reste["adresse"], reste["position"], reste["code_postal"]), ("", "", ""))

    def test_activite_du_responsable(self):
        self.assertIn("connexion", self.site.get("/personnel/activite").location)
        quand = {
            "2026-12-02 09:00": ("Ali", "livrée"), "2026-12-02 15:00": ("Ali", "expédiée"),
            "2026-12-20 10:00": ("Zoé", "en préparation"), "2026-11-30 10:00": ("Zoé", "livrée"),
        }
        for moment, (nom, statut) in quand.items():
            cree = base.creer_commande(nom, f"{nom}@example.org", "en préparation", "2026-12-23")
            base.modifier(
                "UPDATE commandes SET creee_le = ? WHERE numero = ?", moment, cree["numero"]
            )
            base.changer_commande(cree["numero"], statut, "2026-12-23")
        base.modifier("UPDATE evenements SET date = '2026-12-05 12:00'")

        decembre = statistiques.compter(date(2026, 12, 1), date(2027, 1, 1))
        self.assertEqual(decembre, {
            "creees": 3, "clients": 2, "expediees": 1, "livrees": 2, "demandes": 0,
        })
        jours = statistiques.detailler("mois", date(2026, 12, 1), date(2027, 1, 1))
        self.assertEqual(len(jours), 31)
        self.assertEqual((jours[1]["creees"], jours[1]["clients"]), (2, 1))
        annee = statistiques.detailler("annee", date(2026, 1, 1), date(2027, 1, 1))
        self.assertEqual([m["creees"] for m in annee[-2:]], [1, 3])
        etats = {e["cle"]: e["total"] for e in statistiques.compter_etats()}
        self.assertEqual(etats["livrées"], 3)
        self.assertEqual(etats["retard"], 2)

        self.connecter_responsable()
        base.modifier("DELETE FROM clients WHERE nom = 'Zoé'")
        for periode, attendu in (
            ("mois", "3 commandes de 2 clients en décembre 2026"),
            ("jour&date=2026-12-02", "2 commandes de 1 client le 2 décembre 2026"),
            ("annee", "4 commandes de 2 clients en 2026"),
            ("mois&date=2026-10-05", "Aucune commande créée en octobre 2026"),
            ("n'importe&date=xx", "3 commandes"),
        ):
            with self.subTest(periode):
                page = self.site.get(f"/personnel/activite?periode={periode}")
                self.assertIn(attendu, page.get_data(as_text=True))
                self.assertNotIn("non disponible", page.get_data(as_text=True))
        for etat in statistiques.ETATS:
            page = self.site.get("/personnel/commandes", query_string={"etat": etat})
            self.assertEqual(page.status_code, 200)

    def test_numero_deja_pris(self):
        tirages = [1, 1, 2]
        with patch.object(base.secrets, "randbelow", side_effect=tirages):
            numeros = [
                base.creer_commande("Ali", "ali@example.org", "expédiée", None)["numero"]
                for _ in range(2)
            ]
        self.assertEqual(numeros, ["C100001", "C100002"])

    def test_horaire_impossible_refuse(self):
        self.connecter_responsable()
        page = self.envoyer(
            "/personnel/equipe", nom="Zoé", courriel="zoe@example.org", debut="17:00", fin="09:00"
        )
        self.assertIn("après l’heure de début", page)
        self.assertEqual(base.lire("SELECT * FROM employes"), [])

    def test_historique_du_client(self):
        self.assertIn("connexion", self.site.get("/personnel/clients/1").location)
        base.modifier("UPDATE clients SET courriel = 'lea@example.com' WHERE nom = 'Léa'")
        self.signaler()
        self.connecter_responsable()
        for statut in ("expédiée", "expédiée", "livrée"):
            self.envoyer("/personnel/commandes/C103", statut=statut)
        [c103] = base.commandes_du_client(self.lea["id"])
        self.assertEqual([e["statut"] for e in c103["evenements"]], ["livrée", "expédiée"])

        self.connecter()
        page = self.site.get(f"/personnel/clients/{self.lea['id']}").get_data(as_text=True)
        for attendu in ("Historique de C103", "Remboursement pour C103", "D0001"):
            self.assertIn(attendu, page)
        self.assertEqual(self.site.get("/personnel/clients/99").status_code, 404)

        self.envoyer("/quitter")
        page = self.envoyer("/identification", commande="C101", courriel="max@example.com")
        self.assertIn("Bonjour Max", page)
        self.assertNotIn("C103", page)
        self.assertNotIn("D0001", page)

    def test_essais_limites(self):
        for _ in range(self.web.ESSAIS_PERMIS):
            self.envoyer("/identification", commande="C103", courriel="x@example.com")
        page = self.envoyer("/identification", commande="C103", courriel=self.lea["courriel"])
        self.assertIn("Trop d’essais", page)

    def test_commande_d_un_autre_client_invisible(self):
        self.envoyer("/identification", commande="C103", courriel=self.lea["courriel"])
        self.ecrire(
            "Où en est C101 ?",
            gemini(appel("chercher_commande", numero="C101")), gemini({"text": "Introuvable."}),
        )
        envoye = json.dumps(self.appels.call_args.args[2]["contents"], ensure_ascii=False)
        self.assertIn('"trouvee": false', envoye)
        self.assertNotIn("en préparation", envoye)

    def contenus(self):
        return self.appels.call_args.args[2]["contents"]

    def test_question_avant_identification(self):
        page = self.site.get("/").get_data(as_text=True)
        self.assertIn("Votre message", page)
        self.assertNotIn("Numéro de commande", page)
        page = self.ecrire(
            "Où est mon colis ?", gemini(appel("demander_precision", question="Quel numéro ?"))
        )
        self.assertIn("Donnez-moi votre numéro", page)
        self.assertNotIn("Quel numéro ?", page)

        reponses = [
            gemini(appel("chercher_commande", numero="C103")), gemini({"text": "Elle est livrée."})
        ]
        with patch.object(main, "envoyer_json", side_effect=reponses) as self.appels:
            page = self.envoyer(
                "/identification", commande="C103", courriel=self.lea["courriel"]
            )
        self.assertEqual(self.contenus()[0]["parts"], [{"text": "Où est mon colis ?"}])
        consigne = self.appels.call_args.args[2]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("ses commandes sont : C103", consigne)
        self.assertIn("Elle est livrée.", page)
        self.assertNotIn('class="identite"', page)

    def test_numero_et_courriel_ecrits_dans_la_discussion(self):
        page = self.ecrire(
            "Où en est C103 ?", gemini(appel("chercher_commande", numero="C103"))
        )
        self.assertIn("Pour ouvrir C103, il me faut le courriel", page)
        page = self.ecrire("x@example.com")
        self.assertIn("aucune commande", page)
        page = self.ecrire(
            f"pardon, {self.lea['courriel']}",
            gemini(appel("chercher_commande", numero="C103")), gemini({"text": "Elle est livrée."}),
        )
        self.assertIn("Bonjour Léa", page)
        self.assertIn("Elle est livrée.", page)
        self.assertNotIn("@", json.dumps(self.contenus()))

    def test_visiteur_sans_commande(self):
        self.employe("awa")
        page = self.ecrire(
            "Vous livrez à Gatineau ?", gemini(appel("transferer_humain", motif="Hors sujet"))
        )
        self.assertIn("Votre nom", page)
        self.assertEqual(base.lire_demandes(), [])
        page = self.envoyer("/identification", nom="Paul", courriel="paul@example.org")
        self.assertIn("demande D0001", page)
        [demande] = base.lire_demandes()
        self.assertEqual(
            (demande["client"], demande["message"]), ("Paul", "Vous livrez à Gatineau ?")
        )
        self.assertNotIn("Vos demandes", page)

    def test_commande_unique_jamais_redemandee(self):
        self.envoyer("/identification", commande="C103", courriel=self.lea["courriel"])
        page = self.ecrire(
            "Où est mon colis ?",
            gemini(appel("demander_precision", question="Quel numéro ?")),
            gemini(appel("chercher_commande", numero="C103")), gemini({"text": "Livrée."}),
        )
        self.assertNotIn("Quel numéro ?", page)
        self.assertIn("Livrée.", page)

    def test_choix_entre_plusieurs_commandes(self):
        self.employe("awa")
        base.modifier("UPDATE commandes SET client_id = ? WHERE numero = 'C102'", self.lea["id"])
        self.envoyer("/identification", commande="C103", courriel=self.lea["courriel"])
        transfert = gemini(appel("transferer_humain", motif="Remboursement"))
        page = self.ecrire("Je veux un <b>remboursement</b>", transfert)
        self.assertIn("Pour quelle commande ?", page)
        self.assertIn('data-message="C102"', page)
        self.assertNotIn("<b>", page)
        page = self.ecrire("C103")
        self.appels.assert_not_called()
        self.assertIn("demande D0001", page)
        [demande] = base.lire_demandes()
        self.assertEqual((demande["commande"], demande["employe"]), ("C103", "awa"))

    def test_panne_de_gemini(self):
        self.envoyer("/identification", commande="C103", courriel=self.lea["courriel"])
        with redirect_stderr(io.StringIO()):
            self.assertIn("pas à répondre", self.ecrire("C103 ?", TimeoutError("x")))

    def test_espace_employe_protege(self):
        for page in ("/personnel", "/personnel/equipe", "/personnel/clients"):
            self.assertIn("/personnel/connexion", self.site.get(page).location)
        self.signaler()
        self.envoyer("/personnel/demandes/1", choix="1")
        self.assertEqual(self.etat(), "en attente")
        self.assertIn("refusé", self.envoyer("/personnel/responsable", mot_de_passe="non"))
        self.assertIn("refusé", self.envoyer(
            "/personnel/connexion", courriel="awa@example.com", mot_de_passe=""
        ))

    def test_formulaire_d_un_autre_site_refuse(self):
        self.assertEqual(self.site.post("/identification", data={}).status_code, 400)
        self.assertEqual(self.site.get("/", headers={"Host": "pirate.test"}).status_code, 400)

    def test_decision_depuis_le_site(self):
        self.connecter()
        self.signaler()
        self.assertIn("D0001 approuvée", self.envoyer("/personnel/demandes/1", choix="1"))
        self.assertIn("déjà été décidée", self.envoyer("/personnel/demandes/1", choix="0"))
        [demande] = base.lire_demandes()
        self.assertEqual((demande["etat"], demande["decidee_par"]), ("approuvée", "awa"))

    def test_sa_propre_demande_refusee_sur_le_site(self):
        self.connecter("lea")
        self.signaler()
        self.assertNotIn("Approuver", self.site.get("/personnel").get_data(as_text=True))
        self.assertIn("propre demande", self.envoyer("/personnel/demandes/1", choix="1"))
        self.assertEqual(self.etat(), "en attente")

    def test_roles_separes(self):
        self.signaler()
        self.connecter_responsable()
        self.assertEqual(self.site.get("/personnel/equipe").status_code, 200)
        self.envoyer("/personnel/demandes/1", choix="1")
        self.assertEqual(self.etat(), "en attente")
        identifiant = self.connecter()
        for page in ("/personnel/equipe", "/personnel/clients"):
            self.assertEqual(self.site.get(page).status_code, 403)
        self.envoyer("/personnel/disponibilite")
        [employe] = base.lire("SELECT * FROM employes WHERE id = ?", identifiant)
        self.assertEqual(employe["disponible"], 0)

    def test_code_d_acces_puis_mot_de_passe(self):
        self.connecter_responsable()
        page = self.envoyer("/personnel/equipe", nom="Zoé", courriel="zoe@gmail.com")
        code = re.search(r"Zoé : ([0-9a-f]{10})", page)[1]
        self.envoyer("/quitter")
        acces = {"courriel": "ZOE@gmail.com", "mot_de_passe": code}
        self.assertIn("Choisissez votre mot", self.envoyer("/personnel/connexion", **acces))
        self.assertIn("mot-de-passe", self.site.get("/personnel").location)
        nouveau = {"nouveau": "zoe-secret", "confirmation": "autre"}
        self.assertIn("différents", self.envoyer("/personnel/mot-de-passe", **nouveau))
        nouveau["confirmation"] = "zoe-secret"
        self.assertIn("enregistré", self.envoyer("/personnel/mot-de-passe", **nouveau))
        self.assertEqual(self.site.get("/personnel").status_code, 200)

        # Un nouvel accès déconnecte la session ouverte et annule l'ancien mot de passe.
        [zoe] = base.lire("SELECT * FROM employes")
        with redirect_stdout(io.StringIO()), self.site.application.test_request_context():
            self.web.donner_acces(zoe)
        self.assertIn("connexion", self.site.get("/personnel").location)
        base.modifier("UPDATE employes SET code_expire = '2020-01-01 00:00'")
        self.assertIsNone(self.web.verifier_employe("zoe@gmail.com", code))

    def test_gestion_de_l_equipe_et_des_clients(self):
        self.connecter_responsable()
        saisie = {"nom": "Zoé", "courriel": "zoe@gamil.com"}
        self.assertIn("ressemble à « gmail.com »", self.envoyer("/personnel/equipe", **saisie))
        self.assertEqual(base.lire("SELECT * FROM employes"), [])
        self.envoyer("/personnel/equipe", **saisie | {"courriel": "zoe@gmail.com"})
        self.envoyer("/personnel/equipe/1/disponibilite")
        [zoe] = base.lire("SELECT * FROM employes")
        self.assertEqual((zoe["nom"], zoe["disponible"]), ("Zoé", 0))

        self.envoyer("/personnel/clients/1/supprimer")
        self.assertIsNone(base.trouver_client({"C103"}))


class ReseauTest(unittest.TestCase):
    def envoyer(self, *reponses):
        with (
            patch.object(main, "urlopen", side_effect=reponses) as self.appels,
            patch.object(main.time, "sleep") as self.pause,
            redirect_stderr(io.StringIO()),
        ):
            return main.envoyer_json("https://exemple.test", {}, {})

    @staticmethod
    def erreur(code):
        return HTTPError("url", code, "", {}, io.BytesIO(b"{}"))

    def test_nouvel_essai_si_service_occupe(self):
        self.assertEqual(self.envoyer(self.erreur(503), io.BytesIO(b'{"ok": 1}')), {"ok": 1})
        self.pause.assert_called_once_with(main.ATTENTES[0])

    def test_abandon(self):
        for code, essais in ((400, 1), (503, len(main.ATTENTES) + 1)):
            with self.subTest(code), self.assertRaises(HTTPError) as contexte:
                self.envoyer(*[self.erreur(code) for _ in range(essais)])
            contexte.exception.close()
            self.assertEqual(self.appels.call_count, essais)


@unittest.skipUnless(importlib.util.find_spec("mcp"), "module mcp absent")
class ServeurMcpTest(unittest.TestCase):
    def test_echange_reel(self):
        self.assertEqual(main.chercher_commande_mcp("C102"), main.charger_commandes()["C102"])
        self.assertIsNone(main.chercher_commande_mcp("C999"))


if __name__ == "__main__":
    unittest.main()
