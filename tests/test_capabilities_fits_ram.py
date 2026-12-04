"""Unit tests for separating 'fits Mac, not installed' from 'no Mac fits' in capabilities."""
from __future__ import annotations

import unittest
from unittest import mock

from components.hub.backend import capabilities


def _worker(*, machine_id: str, service_id: str, online: bool = True, ready: bool = True) -> dict:
    return {
        "studio_type": "image",
        "studio_version": "0.6.0",
        "service_id": service_id,
        "physical_machine_id": machine_id,
        "hardware_profile": None,
        "online": online,
        "ready": ready,
        "busy": False,
        "physical_machine_busy": False,
        "standing_by": False,
        "drained": False,
        "maintenance": False,
        "machine_quarantined": False,
        "managed_release": None,
        "last_seen_at": None,
        "available_capacity": {"slots": 1 if ready else 0, "slots_total": 1, "shared_by_physical_machine": True},
        "models": [],
    }


def _model(*, repo: str, hub_cached: bool, min_total_memory_gb: int,
           memory_eligible: bool | None = None, execution_ready: bool = True) -> dict:
    payload = {
        "repo": repo,
        "model_id": repo,
        "hub_modality": "image",
        "hub_operation": "image.generation",
        "hub_cached": hub_cached,
        "runtime_compatible": True,
        "hub_ready": True,
        "available": True,
        "runtime_ready": True,
        "qualified_revision_match": True,
        "execution_ready": execution_ready,
        "min_total_memory_gb": min_total_memory_gb,
    }
    if memory_eligible is not None:
        payload["memory_eligible"] = memory_eligible
    return payload


class CapabilitiesFitsRamTests(unittest.TestCase):
    def test_fits_not_installed_vs_no_mac_fits(self) -> None:
        hosts = {
            "mac-32": (True, {"total_gb": 32.0, "available_gb": 20.0}),
            "mac-8": (True, {"total_gb": 8.0, "available_gb": 5.0}),
        }

        def fake_host(machine: str):
            return hosts[machine]

        with mock.patch.object(capabilities, "_machine_host", side_effect=fake_host):
            # Case 1: 32 GB Mac fits 16 GB model, not installed; 8 GB Mac does not fit.
            w32 = _worker(machine_id="mac-32", service_id="image@mac-32")
            w8 = _worker(machine_id="mac-8", service_id="image@mac-8")
            m32 = capabilities._model_capability(
                _model(repo="test/16gb-model", hub_cached=False, min_total_memory_gb=16, execution_ready=False),
                {"machine": "mac-32", "modality": "image"},
                w32,
            )
            m8 = capabilities._model_capability(
                _model(repo="test/16gb-model", hub_cached=False, min_total_memory_gb=16, execution_ready=False),
                {"machine": "mac-8", "modality": "image"},
                w8,
            )
            self.assertFalse(m32["availability"]["installed"])
            self.assertTrue(m32["availability"]["fits_ram"])
            self.assertFalse(m32["availability"]["capacity_eligible"])

            self.assertFalse(m8["availability"]["installed"])
            self.assertFalse(m8["availability"]["fits_ram"])
            self.assertFalse(m8["availability"]["capacity_eligible"])

            w32["models"] = [m32]
            w8["models"] = [m8]
            supply = capabilities._model_supply([w32, w8])
            self.assertEqual(len(supply), 1)
            row = supply[0]
            self.assertEqual(row["installed_count"], 0)
            self.assertEqual(row["installed_machine_count"], 0)
            self.assertEqual(row["fits_not_installed_count"], 1)
            self.assertEqual(row["eligible_physical_slots_total"], 0)

    def test_no_mac_fits_has_zero_fits_not_installed(self) -> None:
        with mock.patch.object(
            capabilities, "_machine_host",
            return_value=(True, {"total_gb": 8.0, "available_gb": 5.0}),
        ):
            w8 = _worker(machine_id="mac-8", service_id="image@mac-8")
            m8 = capabilities._model_capability(
                _model(repo="test/24gb-model", hub_cached=False, min_total_memory_gb=24, execution_ready=False),
                {"machine": "mac-8", "modality": "image"},
                w8,
            )
            w8["models"] = [m8]
            supply = capabilities._model_supply([w8])
            row = supply[0]
            self.assertFalse(m8["availability"]["fits_ram"])
            self.assertFalse(m8["availability"]["capacity_eligible"])
            self.assertEqual(row["installed_count"], 0)
            self.assertEqual(row["fits_not_installed_count"], 0)

    def test_installed_and_fits_keeps_capacity_eligible_semantics(self) -> None:
        with mock.patch.object(
            capabilities, "_machine_host",
            return_value=(True, {"total_gb": 32.0, "available_gb": 24.0}),
        ):
            w32 = _worker(machine_id="mac-32", service_id="image@mac-32")
            m32 = capabilities._model_capability(
                _model(repo="test/16gb-installed", hub_cached=True, min_total_memory_gb=16, execution_ready=True),
                {"machine": "mac-32", "modality": "image"},
                w32,
            )
            w32["models"] = [m32]
            supply = capabilities._model_supply([w32])
            row = supply[0]
            self.assertTrue(m32["availability"]["installed"])
            self.assertTrue(m32["availability"]["fits_ram"])
            self.assertTrue(m32["availability"]["capacity_eligible"])
            self.assertEqual(row["installed_count"], 1)
            self.assertEqual(row["fits_not_installed_count"], 0)
            self.assertEqual(row["eligible_physical_slots_total"], 1)

    def test_reported_memory_eligible_false_marks_fits_ram_false(self) -> None:
        with mock.patch.object(
            capabilities, "_machine_host",
            return_value=(True, {"total_gb": 32.0, "available_gb": 24.0}),
        ):
            w32 = _worker(machine_id="mac-32", service_id="image@mac-32")
            m32 = capabilities._model_capability(
                _model(repo="test/reported-ineligible", hub_cached=False,
                       min_total_memory_gb=16, memory_eligible=False, execution_ready=False),
                {"machine": "mac-32", "modality": "image"},
                w32,
            )
            self.assertFalse(m32["availability"]["fits_ram"])
            self.assertFalse(m32["availability"]["capacity_eligible"])


if __name__ == "__main__":
    unittest.main()
