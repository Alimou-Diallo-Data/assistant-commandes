import importlib.util
import io
import json
import smtplib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

import alertes
import coffre
import configurer
import evaluer_brouillons
import main
import registres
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
    dossier = Path(unittest.enterModuleContext(TemporaryDirectory()))
    for module in (registres, configurer):
        unittest.enterModuleContext(
            patch.object(module, "FICHIER_CLIENTS", dossier / "clients.json")
        )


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


class AlerteTest(unittest.TestCase):
    LUNDI_10H = datetime(2026, 12, 28, 10, 0)
    DIMANCHE = datetime(2026, 12, 27, 10, 0)
    TWILIO = {
        "TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "jeton",
        "TWILIO_NUMERO": "+15145550100",
    }

    def setUp(self):
        dossier = Path(self.enterContext(TemporaryDirectory()))
        self.employes = dossier / "employes.json"
        self.enterContext(patch.object(alertes, "FICHIER_EMPLOYES", self.employes))
        self.enterContext(patch.object(alertes, "FICHIER_DEMANDES", dossier / "demandes.jsonl"))
        self.enterContext(patch.dict("os.environ", clear=True))
        self.envoi = self.enterContext(patch.object(alertes, "urlopen"))

    def enregistrer(self, *employes):
        self.employes.write_text(json.dumps(employes), encoding="utf-8")

    @staticmethod
    def employe(nom, **champs):
        base = {"nom": nom, "courriel": f"{nom}@example.com", "disponible": True}
        return base | champs

    def test_disponibilite_et_horaire(self):
        bureau = self.employe("a", jours=["lundi"], debut="09:00", fin="17:00")
        self.assertTrue(alertes.est_disponible(bureau, self.LUNDI_10H))
        self.assertFalse(alertes.est_disponible(bureau, self.LUNDI_10H.replace(hour=17)))
        self.assertFalse(alertes.est_disponible(bureau, self.DIMANCHE))
        self.assertFalse(
            alertes.est_disponible(self.employe("b", disponible=False), self.LUNDI_10H)
        )

    def test_repartition_et_journal(self):
        self.enregistrer(self.employe("a"), self.employe("b"))
        noms = [
            alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)["employe"]
            for _ in range(3)
        ]
        self.assertEqual(noms, ["a", "b", "a"])
        numeros = [d["numero"] for d in alertes.lire_demandes()]
        self.assertEqual(numeros, ["D0001", "D0002", "D0003"])
        self.envoi.assert_not_called()

    def test_personne_disponible(self):
        self.enregistrer(self.employe("a", disponible=False))
        demande = alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
        self.assertIsNone(demande["employe"])
        self.assertEqual(len(alertes.lire_demandes()), 1)

    def test_envoi_du_texto(self):
        self.enregistrer(self.employe("a", telephone="+15145550101"))
        with patch.dict("os.environ", self.TWILIO):
            demande = alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
        self.assertIn("accepté", demande["alerte"])
        corps = parse_qs(self.envoi.call_args.args[0].data.decode())
        self.assertEqual(corps["To"], ["+15145550101"])
        self.assertEqual(corps["Body"], ["Demande D0001 a traiter : Retour"])

    def test_envoi_du_courriel(self):
        self.enregistrer(self.employe("a", sujet_ntfy="mon-sujet"))
        acces = {"COURRIEL_EXPEDITEUR": "moi@example.com", "COURRIEL_MOT_DE_PASSE": "ab cd"}
        with (
            patch.dict("os.environ", acces),
            patch.object(alertes.smtplib, "SMTP_SSL") as serveur,
        ):
            smtp = serveur.return_value.__enter__.return_value
            demande = alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
            smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"non")
            refus = alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
        self.assertEqual(demande["alerte"], "courriel envoyé")
        self.assertEqual(smtp.login.call_args.args, ("moi@example.com", "abcd"))
        courriel = smtp.send_message.call_args.args[0]
        self.assertEqual(courriel["To"], "a@example.com")
        self.assertEqual(courriel["Subject"], f"Demande D0001 à traiter [{demande['jeton']}]")
        self.assertIn("refusé", refus["alerte"])
        self.envoi.assert_not_called()

    def test_envoi_ntfy(self):
        self.enregistrer(self.employe("a", sujet_ntfy="mon-sujet"))
        demande = alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
        self.assertEqual(demande["alerte"], "notification envoyée")
        self.assertEqual(json.loads(self.envoi.call_args.args[0].data)["topic"], "mon-sujet")

    def test_echec_conserve_la_demande(self):
        self.enregistrer(self.employe("a", telephone="+15145550101"))
        self.envoi.side_effect = HTTPError("url", 400, "", {}, io.BytesIO(b'{"code": 21608}'))
        with patch.dict("os.environ", self.TWILIO):
            alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
        self.assertIn("21608", alertes.lire_demandes()[0]["alerte"])
        self.envoi.assert_called_once()

    def test_exemple_jamais_contacte(self):
        with patch.dict("os.environ", self.TWILIO):
            demande = alertes.signaler_demande("Retour", "Bonjour", maintenant=self.LUNDI_10H)
        self.assertIn("simulation", demande["alerte"])
        self.envoi.assert_not_called()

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


class SuiviTest(unittest.TestCase):
    def setUp(self):
        dossier = Path(self.enterContext(TemporaryDirectory()))
        employes = dossier / "employes.json"
        employes.write_text(json.dumps([
            {"nom": "Awa", "courriel": "awa@example.com", "disponible": True},
        ]), encoding="utf-8")
        self.enterContext(patch.object(alertes, "FICHIER_EMPLOYES", employes))
        self.enterContext(patch.object(alertes, "FICHIER_DEMANDES", dossier / "demandes.jsonl"))
        acces = {"COURRIEL_EXPEDITEUR": "moi@example.com", "COURRIEL_MOT_DE_PASSE": "code"}
        self.enterContext(patch.dict("os.environ", acces, clear=True))
        serveur = self.enterContext(patch.object(alertes.smtplib, "SMTP_SSL"))
        self.smtp = serveur.return_value.__enter__.return_value

    def envoyes(self):
        return [(m.args[0]["To"], m.args[0]["Subject"]) for m in self.smtp.send_message.mock_calls]

    def repondre(self, demande, texte, expediteur="Awa <awa@example.com>", reponse=True):
        message = EmailMessage()
        message["From"] = expediteur
        message["Subject"] = f"Re: Demande [{demande['jeton']}]"
        if reponse:
            message["In-Reply-To"] = "<original@example.com>"
        message.set_content(texte)
        with patch.object(suivi.imaplib, "IMAP4_SSL", return_value=FausseBoite(message)):
            return suivi.verifier_reponses()

    def signaler(self, motif="Remboursement de C103"):
        client = {"nom": "Léa", "courriel": "client@example.com", "commande": "C103"}
        return alertes.signaler_demande(motif, "Bonjour", client)

    def etat(self):
        return alertes.lire_demandes()[-1]["etat"]

    def test_parcours_complet(self):
        for chiffre, etat in (("1", "approuvée"), ("0", "refusée")):
            with self.subTest(etat):
                self.smtp.reset_mock()
                demande = self.signaler()
                numero = demande["numero"]
                self.assertTrue(demande["client_prevenu"])
                self.repondre(demande, f"{chiffre}\n\nEnvoyé de mon iPhone\n\n> 1 = approuver")
                self.assertEqual(self.etat(), etat)
                self.assertEqual(self.envoyes(), [
                    ("awa@example.com", f"Demande {numero} à traiter [{demande['jeton']}]"),
                    ("client@example.com", f"Votre demande {numero} est reçue"),
                    ("client@example.com", f"Votre demande {numero} est {etat}"),
                ])
                corps = self.smtp.send_message.call_args.args[0].get_content()
                self.assertIn("Bonjour Léa", corps)
                self.assertIn(f"commande C103) a été {etat}", corps)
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
        self.assertEqual(self.etat(), "en attente")
        self.repondre(demande, "1")
        self.assertEqual(self.etat(), "approuvée")

    def test_client_informe_plus_tard_si_envoi_echoue(self):
        demande = self.signaler()
        self.smtp.send_message.side_effect = OSError("panne")
        with self.assertRaises(OSError):
            self.repondre(demande, "1")
        self.smtp.send_message.side_effect = None
        self.assertIn("Client informé", self.repondre(demande, "1")[0])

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


class ConfigurationTest(unittest.TestCase):
    def setUp(self):
        dossier = Path(self.enterContext(TemporaryDirectory()))
        self.employes, self.clients = dossier / "employes.json", dossier / "clients.json"
        commandes = dossier / "commandes.json"
        commandes.write_text(json.dumps(COMMANDES), encoding="utf-8")
        self.enterContext(patch.object(configurer, "FICHIER_EMPLOYES", self.employes))
        self.enterContext(patch.object(configurer, "FICHIER_CLIENTS", self.clients))
        self.enterContext(patch.object(registres, "FICHIER_CLIENTS", self.clients))
        self.enterContext(patch.object(configurer, "FICHIER_COMMANDES", commandes))
        self.enterContext(patch.object(main, "FICHIER_COMMANDES", commandes))
        self.enterContext(patch.dict("os.environ", clear=True))
        self.coffre = FauxCoffre()
        self.enterContext(patch.object(coffre, "keyring", self.coffre))
        self.sortie = self.enterContext(redirect_stdout(io.StringIO()))

    def repondre(self, *saisies, code="abcd efgh\xa0ijkl mnop"):
        with (
            patch("builtins.input", side_effect=[*saisies, ""]),
            patch.object(configurer, "getpass", return_value=code),
        ):
            configurer.main()

    def test_gestion_des_employes(self):
        self.repondre("1", "Awa", "awa", "awa@example.com", "514 555-0101")
        self.assertEqual(registres.lire_liste(self.employes), [{
            "nom": "Awa", "courriel": "awa@example.com",
            "telephone": "+15145550101", "disponible": True,
        }])
        self.repondre("2", "1")
        self.assertFalse(registres.lire_liste(self.employes)[0]["disponible"])
        self.repondre("3", "1")
        self.assertEqual(registres.lire_liste(self.employes), [])

    def test_clients_et_commandes(self):
        self.repondre("7", "Léa", "lea@gamil.com", "o", "c103")
        self.repondre("7", "Léa", "lea@gmail.com", "C200", "2", "2027-01-05")
        self.assertEqual(registres.lire_liste(self.clients), [
            {"nom": "Léa", "courriel": "lea@gmail.com", "commandes": ["C103", "C200"]},
        ])
        self.assertEqual(
            main.charger_commandes()["C200"],
            {"statut": "expédiée", "date_estimee": "2027-01-05"},
        )
        self.repondre("7", "Max", "max@uqam.ca", "C103")
        self.assertIn("appartient déjà à Léa", self.sortie.getvalue())
        self.repondre("7", "Max", "max@uqam.ca", "C101")

        self.assertEqual(registres.trouver_client({"C200"})["courriel"], "lea@gmail.com")
        self.assertIsNone(registres.trouver_client({"C102"}))
        self.assertIsNone(registres.trouver_client({"C101", "C103"}))
        self.assertEqual(main.identifier_client("Remboursez C103")["nom"], "Léa")
        with patch("builtins.input", return_value="101"):
            self.assertEqual(main.identifier_client("Remboursez-moi")["nom"], "Max")

    def test_courriels_actives_puis_desactives(self):
        with patch.object(alertes.smtplib, "SMTP_SSL") as serveur:
            self.repondre("5", "moi@example.com")
        smtp = serveur.return_value.__enter__.return_value
        smtp.login.assert_called_once_with("moi@example.com", "abcdefghijklmnop")
        self.assertEqual(coffre.lire_secret("COURRIEL_EXPEDITEUR"), "moi@example.com")
        self.assertNotIn("abcdefgh", self.sortie.getvalue())
        self.repondre("6")
        self.assertEqual(self.coffre, {})

    def test_code_refuse_non_enregistre(self):
        with patch.object(alertes.smtplib, "SMTP_SSL") as serveur:
            smtp = serveur.return_value.__enter__.return_value
            smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"non")
            self.repondre("5", "moi@example.com")
        self.assertEqual(self.coffre, {})

    def test_cle_gemini(self):
        self.repondre("4", code="ma-cle")
        self.assertEqual(coffre.lire_secret("GEMINI_API_KEY"), "ma-cle")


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
