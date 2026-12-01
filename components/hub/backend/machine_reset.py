"""Reset **this Mac** to a clean slate — its group, its name and its history — recoverably.

Uninstall deliberately keeps the Hub's data directory (owner rule 2026-11-12) and leaving a group
deliberately keeps this Mac's identity, so a Mac reinstalled for a clean slate came back with its
old name, its labels and its job history. Neither action is a reset, and `POST /api/hub/fleet/reset`
is the *controller's* roster half, not this Mac's. This is the missing action.

What it refuses: work in flight. An in-flight job's history is exactly the thing being archived, and
a reset under a running job would orphan the worker and the file it is writing. The answer names the
count and archives nothing, so trying again after finishing the jobs is safe.

What it archives, and why each is here rather than kept:

* the machine's name and its per-machine toggles — the old names and labels being erased;
* the studio registry — anything registered by hand, which a clean slate should not inherit;
* the controller identity — the old Machine ID, site and group membership;
* the job and asset history — the ledger;
* the catalog observations — what the old Mac had seen.

**Nothing is deleted.** Every file is moved into `<data dir>/_trash/reset-machine/<utc stamp>/`
(`backend/state_trash`), and the group's credentials are dropped exactly as leaving the group drops
them. What is kept is named in the receipt: the model library, the outputs, the shared voices and
this Mac's own Hub token, none of which live in these files.
"""
from __future__ import annotations

from pathlib import Path

from . import app_release, control_plane, fleet_nodes, peers, registry, state_trash

#: The state a clean slate must not inherit, as `(plain name, path)`. Read at call time: the paths
#: are module constants a test replaces, so binding them once here would miss the replacement.
def state_files() -> list[tuple[str, Path]]:
    from . import ledger
    return [
        ("machine name and labels", registry.LABELS_FILE),
        ("machine toggles", registry.FLAGS_FILE),
        ("the studio registry", registry.REGISTRY_FILE),
        ("the controller identity", control_plane.SETTINGS_FILE),
        ("the job and asset history", ledger.DB_FILE),
        ("catalog observations", registry.DATA_DIR / "catalog_observations.json"),
    ]


class Refused(Exception):
    """The reset did not happen, and the sentence says why in plain words."""


def in_flight_jobs() -> int:
    """How many items the Jobs page still shows as unfinished (queued, running or uncertain)."""
    from . import broker
    return sum((batch.get("queued") or 0) + (batch.get("retrying") or 0)
               + (batch.get("running") or 0) + (batch.get("cancel_requested") or 0)
               + (batch.get("uncertain") or 0)
               for batch in broker.listed_batches())


def reset_machine(name: str, *, reload_registry=None) -> dict:
    """Forget this Mac's identity, name and history, and start again with `name`.

    `reload_registry` is the running monitor's own `reload_registry`, passed in by the route
    because the monitor holds no module-level instance. Raises `Refused` when work is in flight and
    `OSError` if an archive move fails — a caller must not report "the old files are kept" when
    they are not.
    """
    count = in_flight_jobs()
    if count:
        plural = "job" if count == 1 else "jobs"
        pronoun = "it" if count == 1 else "them"
        raise Refused(f"{count} {plural} {'is' if count == 1 else 'are'} still in flight on this "
                      f"Mac. Finish or cancel {pronoun} first, then reset — nothing was removed.")

    # Archive first, while the files still hold everything: writing the fresh identity below opens
    # a new settings file, and archiving afterwards would keep the new one, not the old.
    archived: dict[str, str] = {}
    for label, path in state_files():
        where = state_trash.move_to_trash(path, reason="reset-machine")
        if where:
            archived[label] = where
    pin = state_trash.move_to_trash(app_release.TRUST_FILE, reason="reset-machine")
    if pin:
        archived["the gateway publisher pin"] = pin

    # The group's credentials come off exactly as they do on `POST /api/hub/fleet/leave`: the
    # Fleet token, the copies held for nodes that missed a rotation, the node credential, and the
    # archived pin above. A fresh token is minted, so the old controller's credential stops
    # working on this Mac at once.
    peers.set_fleet_token("")
    peers.clear_previous_tokens()
    fleet_nodes.set_node_credential(None)

    # The caches still hold the values the files just carried away; drop them before the write
    # below, or the fresh identity would merge into the old one in memory and on disk.
    control_plane.reload_settings_cache()
    registry.reload_machine_metadata()

    fresh = control_plane.defaults()
    settings = control_plane.save_settings({
        "role": "standalone",
        "controller_id": fresh["controller_id"],
        "site_id": fresh["site_id"],
        "site_name": fresh["site_name"],
        "database_mode": "off",
        "parent_controller_url": None,
        "parent_controller_id": None,
        "fleet_credential_origin": "minted",
        "handed_over_to": None,
        "handed_over_at": None,
        "repoint_receipt": None,
    })
    # An empty name clears the label, so the Mac shows its hostname again — still a clean slate.
    if str(name or "").strip():
        registry.set_label("local", name)
    if reload_registry is not None:
        reload_registry()

    return {
        "ok": True, "reset": True,
        "name": control_plane.public_settings()["machine_name"],
        "controller_id": settings["controller_id"],
        "archived": archived,
        # Naming what survived is as load-bearing as what went: an operator reading "reset" has to
        # know his models, his output and his voices are still there.
        "kept": ["this Mac's model library", "its outputs", "its shared voices",
                 "its local Hub token"],
    }
