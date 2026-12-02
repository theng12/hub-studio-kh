"""The roster tells the Gateway which build each Mac is running.

The owner asked why the Gateway's Fleet page cannot say a Mac is on an old copy. The answer was
that no Mac ever told it a version. So every machine row the controller publishes now carries
`app_version` — the Hub's own release version, taken from the bundle/manifest the Mac was staged
from, never a constant typed into this code.

Three rules the tests pin:

* the controller and every node state their version on the rows the Gateway reads
  (`/api/hub/fleet/overview` and `/api/hub/fleet/nodes`);
* a value that is not a version (`unknown` from a development run, or anything malformed) is
  **left off** the row, so the Gateway can say "not reported" instead of showing a meaningless
  number;
* an older Hub that reports no version at all still publishes and parses exactly as before.

The controller and its node are real Hub processes staged from a release manifest whose version
is **0.4.0**, deliberately different from the checkout's VERSION: a literal or a copied constant
would answer 0.6.x, and only reading the staged manifest answers 0.4.0.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "tests"))

from components.hub.backend import fleet_nodes  # noqa: E402
from test_standalone_connections import HubProcess, free_port  # noqa: E402

STUDIOS = [{"id": "image", "modality": "image"}]
STAGED_VERSION = "0.4.0"


class MemberRowTests(unittest.TestCase):
    """The one row shape every caller reads, without a Hub process."""

    def test_a_row_carries_the_version_its_mac_reported(self) -> None:
        row = fleet_nodes._member({"id": "office-imac", "name": "Office", "version": "0.6.264"}, role="agent")
        self.assertEqual("0.6.264", row["app_version"])

    def test_a_row_without_a_version_omits_the_field(self) -> None:
        self.assertNotIn("app_version", fleet_nodes._member({"id": "office-imac", "name": "Office"}, role="agent"))
        self.assertNotIn("app_version",
                         fleet_nodes._member({"id": "x", "version": "unknown"}, role="agent"))

    def test_only_a_version_is_published(self) -> None:
        for value in ("", "unknown", "0.6", "v0.6.265", "0.6.265-beta", "latest", "  "):
            self.assertIsNone(fleet_nodes.app_version_of({"version": value}), repr(value))
        self.assertEqual("0.6.265", fleet_nodes.app_version_of({"version": "0.6.265"}))


class RosterAppVersionTests(unittest.TestCase):
    """A real controller and a real node, each staged from the same release manifest."""

    def setUp(self) -> None:
        self.scratch = tempfile.TemporaryDirectory()
        self.root = Path(self.scratch.name)
        self.addCleanup(self.scratch.cleanup)
        self.manifest = self.root / "release-manifest.json"
        self.manifest.write_text(json.dumps({
            "schema": "studiohub.standalone-release", "schema_version": 1,
            "version": STAGED_VERSION, "components": {},
        }))
        self.env = {"STUDIOHUB_RELEASE_MANIFEST": str(self.manifest)}
        self.controller = HubProcess(
            self.root, "controller", "controller-hub-token",
            workers=[{"id": "voice", "modality": "voice", "port": free_port()}], env=self.env)
        self.controller.start()
        self.addCleanup(self.controller.stop)
        self.identify(self.controller, "controller-hub-token", "controller-mac", "Control Mac",
                      role="controller")
        self.controller_fleet = (self.controller.data / ".fleet_token").read_text().strip()
        self.node = HubProcess(
            self.root, "node", "node-hub-token",
            workers=[{"id": "image", "modality": "image", "port": free_port()}], env=self.env)
        self.node.start()
        self.addCleanup(self.node.stop)
        self.identify(self.node, "node-hub-token", "node-mac", "Node Mac")

    # -- helpers (the documented calls, the way the app makes them) --------
    def request(self, hub: HubProcess, path: str, *, token: str, method: str = "GET",
                payload: dict | None = None):
        headers, body = {}, None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        status, parsed, _ = hub.request(path, token=token, method=method,
                                        headers=headers, body=body)
        return status, parsed

    def identify(self, hub: HubProcess, token: str, machine_id: str, name: str,
                 role: str = "standalone") -> None:
        status, body = self.request(hub, "/api/hub/controller", token=token, method="PUT",
                                    payload={"site_id": machine_id, "site_name": name,
                                             "controller_id": machine_id, "role": role})
        self.assertEqual(200, status, body)

    def join_controller(self) -> str:
        node_id = "node-mac"
        status, body = self.request(
            self.node, "/api/hub/fleet/adopt", token="node-hub-token", method="POST",
            payload={"token": self.controller_fleet, "controller_url": self.controller.base})
        self.assertEqual(200, status, body)
        status, _ = self.request(self.node, "/api/hub/controller", token="node-hub-token",
                                 method="PUT", payload={"role": "agent"})
        self.assertEqual(200, status)
        status, body = self.request(
            self.controller, "/api/hub/fleet/nodes", token=self.controller_fleet, method="POST",
            payload={"node_id": node_id, "name": node_id, "address": self.node.base,
                     "role": "agent", "studios": STUDIOS})
        self.assertEqual(201, status, f"the controller refused the join: {body}")
        return node_id

    def overview(self) -> dict:
        status, body = self.request(self.controller, "/api/hub/fleet/overview",
                                    token=self.controller_fleet)
        self.assertEqual(200, status, body)
        return body

    @staticmethod
    def row(overview: dict, machine: str) -> dict:
        return next(row for row in overview["machines"] if row["machine"] == machine)

    # -- what the Gateway reads --------------------------------------------
    def test_the_controller_and_each_node_state_their_version(self) -> None:
        node_id = self.join_controller()
        self.assertNotEqual(STAGED_VERSION, (PROJECT_ROOT / "VERSION").read_text().strip(),
                            "the fixture must differ from the checkout, or this proves nothing")

        overview = self.overview()
        self.assertEqual(STAGED_VERSION, self.row(overview, "local").get("app_version"),
                         "the controller states its own version")
        self.assertEqual(STAGED_VERSION, self.row(overview, node_id).get("app_version"),
                         "the node's version travels on the controller's roster")

        status, roster = self.request(self.controller, "/api/hub/fleet/nodes",
                                      token=self.controller_fleet)
        self.assertEqual(200, status, roster)
        self.assertEqual(STAGED_VERSION, roster["machine"].get("app_version"))
        entry = next(row for row in roster["nodes"] if row["id"] == node_id)
        self.assertEqual(STAGED_VERSION, entry.get("app_version"))

    def test_a_node_that_never_reported_a_version_publishes_without_one(self) -> None:
        self.join_controller()          # the roster file exists once any Mac has joined
        doc_path = self.controller.data / "fleet_nodes.json"
        document = json.loads(doc_path.read_text())
        document["nodes"]["silent-imac"] = {
            "id": "silent-imac", "name": "Silent", "address": "http://127.0.0.1:1",
            "role": "agent", "studios": [], "joined_at": 1.0, "updated_at": 1.0,
        }
        doc_path.write_text(json.dumps(document))
        os.chmod(doc_path, 0o600)

        status, roster = self.request(self.controller, "/api/hub/fleet/nodes",
                                      token=self.controller_fleet)
        self.assertEqual(200, status, "a roster without a version still publishes")
        entry = next(row for row in roster["nodes"] if row["id"] == "silent-imac")
        self.assertNotIn("app_version", entry)


if __name__ == "__main__":
    unittest.main(verbosity=2)
