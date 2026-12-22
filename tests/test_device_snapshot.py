"""Tests for validated device snapshots and active string ranking."""

import copy
import re
import unittest
from dataclasses import FrozenInstanceError
from typing import Any

from pv_topology.contracts.device_snapshot import DeviceSnapshot, ranked_strings, read_devices


def _string(string_id, number, *, is_main=True, count=None, include_count=True):
    item = {"id": string_id, "name": string_id, "isMain": is_main, "stringNo": number}
    if include_count:
        item["componentCount"] = count
    return item


def _mppt(mppt_id, number, strings):
    return {"id": mppt_id, "name": mppt_id, "mpptNo": number, "strings": strings}


def _inverter(inverter_id, mppts):
    return {
        "id": inverter_id,
        "sn": f"SN-{inverter_id}",
        "name": inverter_id,
        "model": "M-100",
        "mppts": mppts,
    }


def _payload(inverters):
    return {
        "plant_id": 819,
        "plant_name": "Test plant",
        "result": {
            "code": 200,
            "message": "success",
            "data": {
                "station_id": None,
                "ref_plant_id": "819",
                "stationOrigin": "sample",
                "electrical_structure": {
                    "plantId": "0819",
                    "version": "source-v1",
                    "inverters": inverters,
                },
            },
        },
    }


def _sample_inverters():
    return [
        _inverter("inv-1", [
            _mppt("mppt-1", 1, [
                _string("str-10", 10, count=None),
                _string("str-4", 4, is_main=False, count=15),
                _string("str-1", 1, count=10),
            ]),
            _mppt("mppt-2", 2, [
                _string("str-7", 7, include_count=False),
                _string("str-2", 2, count=7),
            ]),
        ]),
        _inverter("inv-2", [
            _mppt("mppt-3", 1, [_string("str-3", 3, count=12)]),
        ]),
    ]


class DeviceSnapshotTests(unittest.TestCase):
    def test_read_devices_preserves_raw_and_normalizes_snapshot(self):
        payload = _payload(_sample_inverters())
        payload["result"]["data"]["station_id"] = 103
        snapshot = read_devices(payload, "0819")

        self.assertIsInstance(snapshot, DeviceSnapshot)
        self.assertEqual(snapshot.plant_id, "819")
        self.assertEqual(snapshot.raw, payload)
        self.assertIsNot(snapshot.raw, payload)
        self.assertEqual([item["id"] for item in snapshot.inverters], ["inv-1", "inv-2"])
        self.assertEqual(snapshot.inverters[0]["sn"], "SN-inv-1")
        self.assertEqual(snapshot.inverters[0]["mppts"][0]["strings"][0]["id"], "str-10")
        self.assertRegex(snapshot.version, re.compile(r"^[0-9a-f]{64}$"))
        with self.assertRaises(FrozenInstanceError):
            setattr(snapshot, "version", "changed")

    def test_version_is_independent_of_array_and_dict_order(self):
        payload = _payload(_sample_inverters())
        reordered = copy.deepcopy(payload)
        inverters = reordered["result"]["data"]["electrical_structure"]["inverters"]
        inverters.reverse()
        for inverter in inverters:
            inverter["mppts"].reverse()
            for mppt in inverter["mppts"]:
                mppt["strings"].reverse()
        reordered["result"]["data"]["electrical_structure"] = {
            key: value
            for key, value in reversed(
                reordered["result"]["data"]["electrical_structure"].items()
            )
        }
        reordered["result"]["data"]["electrical_structure"]["version"] = "source-v2"
        reordered["result"]["data"]["fetched_at"] = "2026-12-22T00:00:00Z"

        first = read_devices(payload, "819")
        second = read_devices(reordered, "819")
        self.assertEqual(first.version, second.version)

        changed = copy.deepcopy(payload)
        changed["result"]["data"]["electrical_structure"]["inverters"][0]["mppts"][0]["strings"][2]["componentCount"] = 11
        self.assertNotEqual(first.version, read_devices(changed, "819").version)

    def test_ranked_strings_uses_numeric_order_and_skips_idle_ports(self):
        inverter = _inverter("inv-1", [
            _mppt("mppt-1", 1, [
                _string("str-10", 10, count=4),
                _string("str-4", 4, is_main=False, count=99),
                _string("str-1", 1, count=10),
            ]),
            _mppt("mppt-2", 2, [
                _string("str-7", 7, include_count=False),
                _string("str-2", 2, count=None),
            ]),
            _mppt("mppt-3", 3, [_string("str-8", 8, is_main=False, count=12)]),
        ])

        rows = ranked_strings(inverter)
        self.assertEqual([row["id"] for row in rows], ["str-1", "str-2", "str-7", "str-10"])
        self.assertEqual([row["active_rank"] for row in rows], [1, 2, 3, 4])
        self.assertEqual([row["mppt_active_rank"] for row in rows], [1, 1, 2, 2])
        self.assertEqual(list(rows[0]), [
            "id", "stringNo", "mppt_id", "mpptNo", "componentCount", "active_rank", "mppt_active_rank",
        ])
        self.assertEqual(rows[2]["componentCount"], None)
        self.assertEqual(rows[0]["componentCount"], 10)
        self.assertEqual((rows[0]["mppt_id"], rows[0]["mpptNo"]), ("mppt-1", 1))

    def test_rejects_malformed_external_shapes_and_success(self):
        baseline = _payload(_sample_inverters())
        cases = [
            (lambda value: value.clear() or value.update({"plant_id": 819}), "result"),
            (lambda value: value["result"].update(code=500), r"result\.code"),
            (lambda value: value["result"].update(code=200.0), r"result\.code"),
            (lambda value: value["result"].update(message="failed"), r"result\.message"),
            (lambda value: value["result"].pop("data"), r"result\.data"),
            (lambda value: value["result"]["data"].update(ref_plant_id=820), "ref_plant_id"),
            (lambda value: value["result"]["data"]["electrical_structure"].update(plantId="820"), "plantId"),
            (lambda value: value["result"]["data"].pop("electrical_structure"), "electrical_structure"),
        ]
        for mutate, message in cases:
            with self.subTest(message=message):
                payload = copy.deepcopy(baseline)
                mutate(payload)
                with self.assertRaisesRegex(ValueError, message):
                    read_devices(payload, "819")
        bad_payload: Any = []
        with self.assertRaisesRegex(ValueError, "payload"):
            read_devices(bad_payload, "819")

    def test_rejects_malformed_structure_ids_and_numbers(self):
        baseline = _payload([_inverter("inv-1", [
            _mppt("mppt-1", 1, [_string("str-1", 1, count=3)]),
            _mppt("mppt-2", 2, [_string("str-2", 2, count=3)]),
        ])])
        cases = [
            (lambda inv: inv.update(id=""), r"inverters\[0\]\.id"),
            (lambda inv: inv["mppts"][0].update(id=1), r"mppts\[0\]\.id"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(id="inv-1"), r"strings\[0\]\.id"),
            (lambda inv: inv["mppts"].__setitem__(1, _mppt("mppt-1", 2, [])), "duplicates an MPPT id"),
            (lambda inv: inv["mppts"][0]["strings"].extend([_string("str-2", 3)]), "duplicates a string id"),
            (lambda inv: inv["mppts"][1].update(mpptNo=1), "duplicates an MPPT number"),
            (lambda inv: inv["mppts"][0].update(mpptNo=0), "positive integer"),
            (lambda inv: inv["mppts"][0].update(mpptNo="1"), "positive integer"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(stringNo=0), "positive integer"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(stringNo="1"), "positive integer"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(stringNo=True), "positive integer"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(isMain=1), "isMain"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(componentCount=-1), "componentCount"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(componentCount=True), "componentCount"),
            (lambda inv: inv["mppts"][0]["strings"][0].update(componentCount=1.5), "componentCount"),
        ]
        for mutate, message in cases:
            with self.subTest(message=message):
                payload = copy.deepcopy(baseline)
                mutate(payload["result"]["data"]["electrical_structure"]["inverters"][0])
                with self.assertRaisesRegex(ValueError, message):
                    read_devices(payload, "819")

    def test_requires_unique_ids_across_inverters_but_allows_repeated_mppt_numbers(self):
        mppt_same_number = _payload([
            _inverter("inv-1", [_mppt("mppt-1", 1, [_string("str-1", 1)])]),
            _inverter("inv-2", [_mppt("mppt-2", 1, [_string("str-2", 1)])]),
        ])
        self.assertEqual(len(read_devices(mppt_same_number, "819").inverters), 2)

        cases = [
            [
                _inverter("inv-1", [_mppt("mppt-1", 1, [_string("str-1", 1)])]),
                _inverter("inv-1", [_mppt("mppt-2", 1, [_string("str-2", 1)])]),
            ],
            [
                _inverter("inv-1", [_mppt("mppt-1", 1, [_string("str-1", 1)])]),
                _inverter("inv-2", [_mppt("mppt-1", 1, [_string("str-2", 1)])]),
            ],
            [
                _inverter("inv-1", [_mppt("mppt-1", 1, [_string("str-1", 1)])]),
                _inverter("inv-2", [_mppt("mppt-2", 1, [_string("str-1", 1)])]),
            ],
            [
                _inverter("inv-1", [_mppt("mppt-1", 1, [_string("inv-2", 1)])]),
                _inverter("inv-2", [_mppt("mppt-2", 1, [_string("str-2", 1)])]),
            ],
        ]
        for inverters in cases:
            with self.assertRaisesRegex(ValueError, "snapshot"):
                read_devices(_payload(inverters), "819")

    def test_missing_component_count_is_unknown_and_ranked_strings_validates_input(self):
        inverter = _inverter("inv-1", [
            _mppt("mppt-1", 1, [_string("str-1", 1, include_count=False)]),
        ])
        self.assertEqual(ranked_strings(inverter)[0]["componentCount"], None)
        inverter["mppts"][0]["strings"][0]["isMain"] = "yes"
        with self.assertRaisesRegex(ValueError, "isMain"):
            ranked_strings(inverter)

    def test_ranked_strings_rejects_duplicate_active_string_numbers_without_id_tiebreak(self):
        inverter = _inverter("inv-1", [
            _mppt("mppt-1", 1, [
                _string("str-a", 5),
                _string("str-idle", 5, is_main=False),
            ]),
            _mppt("mppt-2", 2, [_string("str-b", 5)]),
        ])
        self.assertEqual(read_devices(_payload([inverter]), "819").inverters, [inverter])
        with self.assertRaisesRegex(ValueError, "duplicate active stringNo 5"):
            ranked_strings(inverter)


if __name__ == "__main__":
    unittest.main()
