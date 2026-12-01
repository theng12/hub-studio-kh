"""Reset **this Mac** to a clean slate — and never lose what it archived.

Uninstall keeps the Hub's data directory and leaving a group keeps the identity, so a Mac being
re-prepared for someone else came back with its old name, labels and job history. `POST
/api/hub/reset` is the missing action. These tests pin the three promises that make it safe to
offer at all:

* **Nothing is deleted.** Every identity and history file is moved into `_trash/reset-machine/`;
  the live file is gone and the archived copy is there.
* **A clean slate is actually clean.** The group's credentials are gone, the identity is a fresh
  standalone one, and the name is the one the operator typed.
* **Work in flight refuses it, and nothing is archived.** Archiving a running job's history would
  orphan the job and the file it is writing, so the reset waits for the count to reach zero.

The route is also pinned as *not* reachable by a replayed controller command: it is the same
decision as leaving the group, so `PULL_MEMBERSHIP_PATHS` must carry it.
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from components.hub.backend import (  # noqa: E402
    app_release, auth, broker, control_plane, fleet_nodes, ledger, machine_reset, peers,
    registry)

API = (PROJECT_ROOT / "native" / "StudioAPI.swift").read_text()
VIEWS = (PROJECT_ROOT / "native" / "StudioViews.swift").read_text()


class MachineResetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="studiohub-machine-reset-")
        self.addCleanup(self.temporary.cleanup)
        self.data = Path(self.temporary.name)

        # Every file the reset owns, redirected into this test's directory. Patched by the exact
        # constant the reset reads at call time, so nothing here can touch the real data directory.
        for owner, name, value in (
                (control_plane, "SETTINGS_FILE", self.data / "controller_settings.json"),
                (registry, "DATA_DIR", self.data),
                (registry, "REGISTRY_FILE", self.data / "studios.json"),
                (registry, "LABELS_FILE", self.data / "machine_labels.json"),
                (registry, "FLAGS_FILE", self.data / "machine_flags.json"),
                (ledger, "DB_FILE", self.data / "hub.db"),
                (peers, "FLEET_TOKEN_FILE", self.data / ".fleet_token"),
                (peers, "SHARED_STUDIO_TOKEN_FILE", self.data / ".kh_studio_token"),
                (peers, "PREVIOUS_TOKENS_FILE", self.data / ".fleet_token_previous"),
                (fleet_nodes, "NODE_CREDENTIAL_FILE", self.data / ".node_credential"),
                (app_release, "TRUST_FILE", self.data / ".release_publisher_trust.json")):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        # The writer lock's file lives beside the data directory; none of these tests is about it.
        lock = mock.patch.object(control_plane, "settings_writer_lock",
                                 lambda **kwargs: contextlib.nullcontext())
        lock.start()
        self.addCleanup(lock.stop)

        for owner, name, value in ((control_plane, "_settings_cache", None),
                                   (registry, "_labels_cache", None),
                                   (registry, "_flags_cache", None)):
            previous = getattr(owner, name)
            setattr(owner, name, value)
            self.addCleanup(setattr, owner, name, previous)

        # No work in flight unless a test says so.
        no_work = mock.patch.object(broker, "listed_batches", lambda: [])
        no_work.start()
        self.addCleanup(no_work.stop)

    # -- helpers -------------------------------------------------------------
    def write_state(self) -> None:
        """The Mac the reset is meant to find: named, grouped, with history."""
        control_plane.save_settings({
            "role": "agent", "controller_id": "old-mac-hub", "site_id": "old-site",
            "site_name": "Old Site", "fleet_credential_origin": "adopted",
            "parent_controller_url": "http://100.64.0.1:47873",
            "parent_controller_id": "controller-a"})
        registry.set_label("local", "Old Name")
        registry.set_label("office-imac", "Office iMac")
        self.data.joinpath("studios.json").write_text(json.dumps([{"id": "image"}]))
        self.data.joinpath("machine_flags.json").write_text(json.dumps({"local": {"enabled": True}}))
        ledger.DB_FILE.write_bytes(b"sqlite-history")
        self.data.joinpath("catalog_observations.json").write_text("{}")
        app_release.TRUST_FILE.write_text("{}")
        peers.set_fleet_token("the-old-group-token-123456")
        peers.FLEET_TOKEN_FILE.write_text("the-old-group-token-123456\n")
        fleet_nodes.set_node_credential("borrowed-node-credential")

    def live_files(self) -> list[Path]:
        return [path for _, path in machine_reset.state_files()] + [app_release.TRUST_FILE]

    def archived_dirs(self) -> list[Path]:
        root = self.data / "_trash" / "reset-machine"
        return sorted(root.iterdir()) if root.exists() else []

    # -- nothing is deleted --------------------------------------------------
    def test_every_identity_and_history_file_is_archived_and_the_live_file_is_gone(self) -> None:
        self.write_state()
        receipt = machine_reset.reset_machine("Studio Mini 01")

        self.assertGreaterEqual(len(receipt["archived"]), 6,
                                "a file the reset claims to archive was not recorded")
        for label, where in receipt["archived"].items():
            self.assertTrue(Path(where).exists(), f"{label} was not kept anywhere")
            self.assertIn("_trash/reset-machine", where)
        for label, path in machine_reset.state_files():
            if path in (registry.LABELS_FILE, control_plane.SETTINGS_FILE):
                continue  # both are rewritten with only the new state; checked below
            self.assertFalse(path.exists(), f"{path.name} survived the reset in place")
        self.assertNotIn("old-mac-hub", control_plane.SETTINGS_FILE.read_text(),
                         "the old identity survived in the rewritten settings file")
        self.assertFalse(app_release.TRUST_FILE.exists())
        # The labels file is written again with the new name, and only that: none of the old ones.
        rewritten = json.loads(registry.LABELS_FILE.read_text())
        self.assertEqual({"local": "Studio Mini 01"}, rewritten)
        stamps = self.archived_dirs()
        self.assertTrue(stamps, "nothing landed in _trash/reset-machine")
        # One folder per run; a run that crossed a second boundary may take two, so read them all.
        archived_names = {path.name for stamp in stamps for path in stamp.iterdir()}
        for expected in ("controller_settings.json", "machine_labels.json", "hub.db"):
            self.assertIn(expected, archived_names, f"{expected} is not in the archive")
        # The record kept is the one with the old names in it, not the rewritten file.
        kept_labels = next(stamp / "machine_labels.json" for stamp in stamps
                           if (stamp / "machine_labels.json").exists())
        self.assertIn("Old Name", kept_labels.read_text(),
                      "the archived labels are the new file, so the old names are lost")

    # -- a clean slate is clean ---------------------------------------------
    def test_the_reset_writes_a_fresh_standalone_identity_and_the_typed_name(self) -> None:
        self.write_state()
        receipt = machine_reset.reset_machine("Studio Mini 01")

        saved = json.loads(control_plane.SETTINGS_FILE.read_text())
        self.assertEqual("standalone", saved["role"])
        self.assertIsNone(saved["parent_controller_url"])
        self.assertIsNone(saved["parent_controller_id"])
        self.assertNotEqual("old-mac-hub", saved["controller_id"], "the old Machine ID survived")
        self.assertEqual("minted", saved["fleet_credential_origin"])
        self.assertEqual("Studio Mini 01", registry.label_for("local"))
        self.assertEqual("Studio Mini 01", receipt["name"])
        # The old machine's label is gone with the file; the new name is the only one left.
        self.assertEqual("office-imac", registry.label_for("office-imac"))
        # The group's credentials came off exactly as leaving the group takes them off.
        self.assertIsNone(fleet_nodes.node_credential())
        self.assertNotEqual("the-old-group-token-123456", peers.current_fleet_token())
        self.assertIn("its local Hub token", receipt["kept"])

    def test_an_empty_name_falls_back_to_this_mac_s_own_name_rather_than_an_old_label(self) -> None:
        self.write_state()
        machine_reset.reset_machine("")

        self.assertEqual("local", registry.label_for("local"),
                         "an empty name left the old label behind instead of clearing it")

    # -- work in flight refuses it, and archives nothing --------------------
    def test_work_in_flight_refuses_the_reset_and_keeps_every_file_where_it_was(self) -> None:
        self.write_state()
        before = {path.name: path.read_bytes() for path in self.live_files()
                  if path.exists()}
        busy = [{"id": "batch-1", "queued": 0, "retrying": 0, "running": 1,
                 "cancel_requested": 0, "uncertain": 0}]
        with mock.patch.object(broker, "listed_batches", lambda: busy):
            with self.assertRaises(machine_reset.Refused) as refused:
                machine_reset.reset_machine("Studio Mini 01")

        self.assertEqual([], self.archived_dirs(), "a refused reset archived something")
        after = {path.name: path.read_bytes() for path in self.live_files() if path.exists()}
        self.assertEqual(before, after, "a refused reset changed a file")
        message = str(refused.exception)
        self.assertIn("1 job", message)
        self.assertIn("nothing was removed", message)

    def test_every_unfinished_state_counts_as_in_flight(self) -> None:
        for key in ("queued", "retrying", "running", "cancel_requested", "uncertain"):
            with self.subTest(state=key):
                with mock.patch.object(broker, "listed_batches", lambda: [{key: 1}]):
                    self.assertEqual(1, machine_reset.in_flight_jobs())
        finished = [{"id": "batch-1", "done": 3, "error": 1, "cancelled_items": 2}]
        with mock.patch.object(broker, "listed_batches", lambda: finished):
            self.assertEqual(0, machine_reset.in_flight_jobs())


class ResetRouteTests(unittest.TestCase):
    def test_a_replayed_controller_command_cannot_reset_this_mac(self) -> None:
        self.assertIn(("POST", "/api/hub/reset"), auth.PULL_MEMBERSHIP_PATHS)


class NativeResetWiringTests(unittest.TestCase):
    """The section, the confirmation and the restart, pinned in the Swift source.

    `native/build.sh` proves it compiles; this proves the pieces are wired to each other — the
    same rule the identity and fleet wiring suites follow.
    """

    def test_the_settings_page_carries_a_reset_section_with_its_own_name_field(self) -> None:
        self.assertIn('HubSection("Reset this Mac")', VIEWS)
        self.assertIn("resetMacSettings", VIEWS)
        self.assertIn("resetNameDraft", VIEWS)
        self.assertIn('Button("Reset this Mac…")', VIEWS)

    def test_the_reset_is_confirmed_in_app_and_then_restarts_the_services(self) -> None:
        self.assertIn('.confirmationDialog("Reset this Mac?"', VIEWS)
        self.assertIn('Button("Reset This Mac", role: .destructive)', VIEWS)
        self.assertIn("if await workspace.resetThisMachine(name: name) { studio.restartServices() }",
                      VIEWS)
        # Never a native dialog: a packaged webview drops confirm/alert/prompt silently.
        for forbidden in ("window.confirm", "window.alert", "window.prompt"):
            self.assertNotIn(forbidden, VIEWS)

    def test_the_workspace_posts_to_the_hub_with_its_own_token(self) -> None:
        self.assertIn("func resetThisMachine(name: String) async", API)
        self.assertIn('["api", "hub", "reset"]', API)
        # `sendJSON` goes through `makeRequest`, which is what attaches `X-Hub-Token`.
        self.assertRegex(API, r"sendJSON\(\s*\[\"api\", \"hub\", \"reset\"\]")


if __name__ == "__main__":
    unittest.main()
