"""
In-process mock OpenInverter CANopen node for testing the GUI without hardware.
"""

import json
from pathlib import Path
from typing import Dict, Optional

import canopen

from .fpfloat import fixed_from_float
from .paramdb import (OIVariable, import_database, import_database_json)

DEFAULT_MOCK_DB: Dict[str, dict] = {
    "boost": {
        "unit": "dig",
        "minimum": "0",
        "maximum": "10000",
        "default": "2000",
        "isparam": True,
        "category": "Motor",
        "id": "1",
    },
    "fweak": {
        "unit": "Hz",
        "minimum": "0",
        "maximum": "1000",
        "default": "400",
        "isparam": True,
        "category": "Motor",
        "id": "2",
    },
    "udcmax": {
        "unit": "V",
        "minimum": "0",
        "maximum": "1000",
        "default": "420",
        "isparam": True,
        "category": "Inverter",
        "id": "20",
    },
    "curkp": {
        "unit": "",
        "minimum": "0",
        "maximum": "20000",
        "default": "32",
        "isparam": True,
        "category": "Params",
        "id": "107",
    },
    "dirmode": {
        "unit": (
            "0=Button, 1=Switch, 2=ButtonReversed, "
            "3=SwitchReversed, 4=DefaultForward"
        ),
        "minimum": "0",
        "maximum": "4",
        "default": "1",
        "isparam": True,
        "category": "Params",
        "id": "95",
    },
    "potmin": {
        "unit": "dig",
        "minimum": "0",
        "maximum": "4095",
        "default": "0",
        "isparam": True,
        "category": "Throttle",
        "id": "17",
    },
    "potmax": {
        "unit": "dig",
        "minimum": "0",
        "maximum": "4095",
        "default": "4095",
        "isparam": True,
        "category": "Throttle",
        "id": "18",
    },
    "brakeregen": {
        "unit": "%",
        "minimum": "-100",
        "maximum": "0",
        "default": "-50",
        "isparam": True,
        "category": "Throttle",
        "id": "38",
    },
    "pinswap": {
        "unit": (
            "0=None, 1=PWMOutput13, 2=PWMOutput23, "
            "4=PWMOutput12, 8=SwappedOutput"
        ),
        "minimum": "0",
        "maximum": "15",
        "default": "0",
        "isparam": True,
        "category": "Inverter",
        "id": "66",
    },
    "udc": {
        "unit": "V",
        "isparam": False,
        "id": "2000",
    },
    "idc": {
        "unit": "A",
        "isparam": False,
        "id": "2001",
    },
    "speed": {
        "unit": "rpm",
        "isparam": False,
        "id": "2002",
    },
    "tmpm": {
        "unit": "C",
        "isparam": False,
        "id": "2003",
    },
    "tmphs": {
        "unit": "C",
        "isparam": False,
        "id": "2004",
    },
    "cpuload": {
        "unit": "%",
        "isparam": False,
        "id": "2035",
    },
    "opmode": {
        "unit": (
            "0=Off, 1=Run, 2=ManualRun, 3=Boost, "
            "4=Buck, 5=Sine, 6=AcHeat"
        ),
        "isparam": False,
        "id": "2005",
    },
    "lasterr": {
        "unit": "0=NONE, 1=OVERCURRENT, 2=THROTTLE1, 3=OVERVOLTAGE",
        "isparam": False,
        "id": "2006",
    },
}

DEFAULT_SPOT_VALUES: Dict[str, float] = {
    "udc": 382.5,
    "idc": 12.25,
    "speed": 1450.0,
    "tmpm": 41.5,
    "tmphs": 34.0,
    "cpuload": 23.5,
    "opmode": 1.0,
    "lasterr": 0.0,
}


class MockInverterServer:
    """In-process CANopen virtual server simulating an OpenInverter node."""

    def __init__(
        self,
        database_path: Optional[Path] = None,
        node_id: int = 1,
        channel: str = "oic-mock",
    ) -> None:
        self.node_id = node_id
        self.channel = channel
        raw_json: Dict[str, dict] = {}
        if database_path is not None:
            with open(database_path, encoding="utf-8") as file:
                raw_json = json.load(file)
            self.database = import_database(database_path)
        else:
            raw_json = DEFAULT_MOCK_DB
            self.database = import_database_json(DEFAULT_MOCK_DB)

        self.network = canopen.Network()
        self.network.NOTIFIER_SHUTDOWN_TIMEOUT = 0.0
        self.network.connect(self.channel, interface="virtual")

        self.local_node = canopen.LocalNode(self.node_id, self.database)
        self.network.add_node(self.local_node)

        for item in self.database.names.values():
            if not isinstance(item, OIVariable):
                continue
            entry = raw_json.get(item.name, {})
            if "value" in entry:
                try:
                    self.local_node.sdo[item.name].raw = fixed_from_float(
                        float(entry["value"])
                    )
                    continue
                except (TypeError, ValueError):
                    pass
            if item.isparam and item.default is not None:
                self.local_node.sdo[item.name].raw = item.default
            else:
                sample_val = DEFAULT_SPOT_VALUES.get(item.name, 0.0)
                self.local_node.sdo[item.name].raw = fixed_from_float(
                    sample_val
                )

    def disconnect(self) -> None:
        """Shut down the virtual CANopen server network."""
        try:
            self.network.disconnect()
        except Exception:  # pylint: disable=broad-exception-caught
            pass
