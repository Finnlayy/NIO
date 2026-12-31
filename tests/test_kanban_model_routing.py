"""Abnahmetest fuer die Modellwahl je Agent (``orchestrator/kanban/model_routing.py``).

NIO baut das Modul selbst. Der Test kommt von aussen, weil das Sandbox-Gate Aenderungen unter
``tests/`` ablehnt. Bis das Modul existiert, wird er uebersprungen; danach muss er gruen sein.

Finns zwei harte Regeln: NIO waehlt selbst, ausser er hat das Modell verboten oder es kostet Geld.
Unklar gilt als kostenpflichtig. Die Regeln liegen ausserhalb des Repos und werden im Code geprueft.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

MODULE = "orchestrator.kanban.model_routing"
REPO = Path(__file__).resolve().parent.parent
ROUTES_FILE = REPO / "orchestrator" / "kanban" / "model_routes.json"

ROUTES: dict[str, Any] = {
    "tasks": {"code": ["code-a", "code-b", "auto"], "standard": ["std-a", "auto"]},
    "skills": {"code": "code"},
}


def _rules(kostenlos: list[str], verboten: list[str] | None = None) -> dict[str, Any]:
    return {"kostenlos": kostenlos, "verboten": verboten or []}


@unittest.skipUnless(importlib.util.find_spec(MODULE), "Modul noch nicht gebaut")
class TestModellwahl(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = importlib.import_module(MODULE)

    def _choose(self, rules: dict[str, Any], *, attempt: int = 0, available: frozenset[str] = frozenset(),
                skills: list[str] | None = None, routes: dict[str, Any] | None = None) -> str:
        skills = ["code"] if skills is None else skills
        return self.mod.choose_model(skills, skills, attempt, available, routes=routes or ROUTES, rules=rules)

    def _assert_nichts_erlaubt(self, rules: dict[str, Any], **kwargs: Any) -> None:
        with self.assertRaises(self.mod.ModelRoutingError) as caught:
            self._choose(rules, **kwargs)
        self.assertEqual(caught.exception.reason, "no_allowed_model")

    def test_waehlt_nach_aufgabenart(self) -> None:
        rules = _rules(["code-a", "code-b", "std-a"])
        self.assertEqual(self._choose(rules), "code-a")
        self.assertEqual(self._choose(rules, skills=["unbekannt"]), "std-a")

    def test_skills_des_workers_zaehlen_wenn_die_aufgabe_keinen_kennt(self) -> None:
        modell = self.mod.choose_model(["code"], ["unbekannt"], 0, frozenset(), routes=ROUTES,
                                       rules=_rules(["code-a", "std-a"]))
        self.assertEqual(modell, "code-a")

    def test_neuer_versuch_nimmt_das_naechste_modell(self) -> None:
        rules = _rules(["code-a", "code-b"])
        self.assertEqual([self._choose(rules, attempt=n) for n in range(4)], ["code-a", "code-b", "code-b", "code-b"])

    def test_nimmt_nur_verfuegbare_modelle(self) -> None:
        rules = _rules(["code-a", "code-b"])
        self.assertEqual(self._choose(rules, available=frozenset({"code-b", "fremd"})), "code-b")
        self._assert_nichts_erlaubt(rules, available=frozenset({"fremd"}))

    def test_verbotenes_modell_wird_nie_gewaehlt(self) -> None:
        for muster in ("code-a", "CODE-A", "code-a*"):
            with self.subTest(muster=muster):
                rules = _rules(["code-a", "code-b"], [muster])
                self.assertEqual([self._choose(rules, attempt=n) for n in range(3)], ["code-b"] * 3)
        self._assert_nichts_erlaubt(_rules(["code-a", "code-b"], ["code-*"]))

    def test_platzhalter_im_verbot_wirkt_an_jeder_stelle(self) -> None:
        # Ein Muster, das still nichts sperrt, waere ein ignoriertes Verbot.
        for muster in ("*-a", "*DE-A*", "c*a", "*a", "code-?", "*"):
            with self.subTest(muster=muster):
                self._assert_nichts_erlaubt(_rules(["code-a"], [muster]))
        self.assertEqual(self._choose(_rules(["code-a", "code-b"], ["*-a"])), "code-b")

    def test_nicht_als_kostenlos_belegt_gilt_als_kostenpflichtig(self) -> None:
        self.assertEqual(self._choose(_rules(["code-b"])), "code-b")
        self._assert_nichts_erlaubt(_rules([]))
        # Kein Muster: ein Platzhalter darf nicht versehentlich alles freigeben.
        self._assert_nichts_erlaubt(_rules(["*", "code-*"]))

    def test_auto_umgeht_kein_verbot(self) -> None:
        self.assertEqual(self._choose(_rules(["auto"])), "auto")
        self._assert_nichts_erlaubt(_rules(["auto"], ["irgendein-modell"]))

    def test_pruefmodelle_sind_ausgeschlossen(self) -> None:
        namen = ["llama-prompt-guard-2-86m", "gpt-oss-safeguard-20b"]
        routes = {"tasks": {"code": namen, "standard": namen}, "skills": {"code": "code"}}
        self._assert_nichts_erlaubt(_rules(namen), routes=routes)

    def test_fehlende_oder_kaputte_regeldatei_erlaubt_nichts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kaputt = Path(tmp) / "kaputt.json"
            for inhalt in (
                "{", "[]", '{"kostenlos": "code-a"}', '{"kostenlos": ["code-a"], "verboten": "code-b"}',
                '{"kostenlos": ["code-a"], "verboten": [1]}', '{"kostenlos": ["code-a"], "verboten": [null]}',
                '{"kostenlos": ["code-a", ["code-b"]], "verboten": []}',
            ):
                kaputt.write_text(inhalt, encoding="utf-8")
                with self.subTest(inhalt=inhalt):
                    self._assert_nichts_erlaubt(self.mod.load_rules(kaputt))
            kaputt.write_bytes(b'{"kostenlos": ["code-a\xff"]}')
            self._assert_nichts_erlaubt(self.mod.load_rules(kaputt))
            self._assert_nichts_erlaubt(self.mod.load_rules(Path(tmp) / "fehlt.json"))
            self._assert_nichts_erlaubt(self.mod.load_rules(Path(tmp)))  # Ordner statt Datei
            gut = Path(tmp) / "gut.json"
            gut.write_text(json.dumps(_rules(["code-b"])), encoding="utf-8")
            self.assertEqual(self._choose(self.mod.load_rules(gut)), "code-b")

    def test_nicht_erreichbares_gateway_liefert_leere_menge(self) -> None:
        # Port 0 ist nie erreichbar; es entsteht keine Verbindung nach aussen.
        self.assertEqual(self.mod.available_models("http://127.0.0.1:0/v1", "geheim", timeout_s=0.5), frozenset())

    def _modelle_vom_gateway(self, body: bytes, *, fehlende_bytes: int = 0) -> frozenset[str]:
        """Fragt ein gefaelschtes Gateway ab. ``fehlende_bytes`` laesst die Antwort mittendrin haengen."""
        fertig = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                # ``base_url`` endet auf ``/v1``, wie in config/opencode/opencode.json.
                ok = self.path == "/v1/models" and self.headers.get("Authorization") == "Bearer geheim"
                self.send_response(200 if ok else 404)
                self.send_header("Content-Length", str(len(body) + fehlende_bytes))
                self.end_headers()
                self.wfile.write(body)
                if fehlende_bytes:
                    fertig.wait(10)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/v1"
                return self.mod.available_models(url, "geheim", timeout_s=0.5)
            finally:
                fertig.set()
                server.shutdown()
                thread.join()

    def test_liest_modelle_vom_gateway(self) -> None:
        body = json.dumps({"data": [{"id": "code-a"}, {"id": "auto"}]}).encode()
        self.assertEqual(self._modelle_vom_gateway(body), frozenset({"code-a", "auto"}))

    def test_unerwartete_antwort_des_gateways_liefert_leere_menge(self) -> None:
        for body in (b"[]", b"null", b"kein json", b"\xff", b'{"data": null}', b'{"data": [1]}', b'{"data": [{"name": "x"}]}'):
            with self.subTest(body=body):
                self.assertEqual(self._modelle_vom_gateway(body), frozenset())

    def test_haengendes_gateway_liefert_leere_menge(self) -> None:
        self.assertEqual(self._modelle_vom_gateway(b'{"data": [', fehlende_bytes=50), frozenset())

    def test_mitgelieferte_zuordnung_ist_gueltig(self) -> None:
        routes = self.mod.load_routes(ROUTES_FILE)
        self.assertIn("standard", routes["tasks"])
        # ``code`` ist der Skill, den NIOs Entwicklungsaufgaben tragen.
        self.assertEqual(routes["skills"]["code"], "code")
        # Sonst haengt die Wahl nicht von der Aufgabe ab.
        self.assertNotEqual(routes["tasks"]["code"][0], routes["tasks"]["standard"][0])
        for art in routes["skills"].values():
            self.assertIn(art, routes["tasks"])
        for modelle in routes["tasks"].values():
            self.assertEqual(modelle[-1], "auto")
            for modell in modelle:
                self.assertNotIn("guard", modell.lower())


if __name__ == "__main__":
    unittest.main()
