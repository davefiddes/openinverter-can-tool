"""
CAN interface and serial SLCAN device discovery helpers for the GUI.
"""

from configparser import ConfigParser
from dataclasses import dataclass
import os
from typing import Dict, List, Optional, Tuple

import can
import can.util
from serial.tools import list_ports

# Interfaces safe and fast to probe via python-can auto-detection
AUTODETECT_INTERFACES = ("socketcan", "pcan")

DEFAULT_BITRATES = ("125000", "250000", "500000", "800000", "1000000")


@dataclass(frozen=True)
class CanDeviceOption:
    """Represents a selectable CAN connection option in the GUI."""

    label: str
    interface: Optional[str] = None
    channel: Optional[str] = None
    bitrate: Optional[int] = None
    context: Optional[str] = None


def _load_config_contexts() -> List[Tuple[str, Dict[str, str]]]:
    """Read sections from standard python-can configuration files."""
    parser = ConfigParser()
    parser.optionxform = lambda opt: opt  # type: ignore[method-assign]
    parser.read([os.path.expanduser(p) for p in can.util.CONFIG_FILES])

    sections: List[Tuple[str, Dict[str, str]]] = []
    for section in parser.sections():
        sections.append((section, dict(parser.items(section))))
    return sections


def _format_config_summary(values: Dict[str, str]) -> str:
    iface = values.get("interface") or values.get("bustype") or ""
    channel = values.get("channel") or ""
    bitrate = values.get("bitrate") or ""
    parts = [p for p in (iface, channel) if p]
    summary = ": ".join(parts) if len(parts) == 2 else "".join(parts)
    if bitrate:
        summary = f"{summary} @ {bitrate}" if summary else bitrate
    return summary


def _is_likely_can_port(port) -> bool:
    haystack = " ".join(
        str(getattr(port, attr, "") or "")
        for attr in ("description", "manufacturer", "product", "hwid")
    ).lower()
    return any(
        token in haystack
        for token in ("canable", "cantact", "gvret", "slcan", "can")
    )


def discover_can_devices(timeout: float = 1.0) -> List[CanDeviceOption]:
    """Discover configured python-can contexts, SocketCAN/hardware interfaces,
    and USB serial ports suitable for SLCAN."""
    options: List[CanDeviceOption] = []

    # 1. Standard python-can config file contexts (~/.canrc / can.conf)
    config_sections = _load_config_contexts()
    default_values = dict(config_sections).get("default")
    if default_values:
        summary = _format_config_summary(default_values)
        label = (
            f"Config default ({summary})" if summary else "Config default"
        )
    else:
        label = "Config file / context"
    options.append(CanDeviceOption(label=label, context=None))

    for section, values in config_sections:
        if section == "default":
            continue
        summary = _format_config_summary(values)
        ctx_label = (
            f"Config [{section}] ({summary})"
            if summary
            else f"Config [{section}]"
        )
        options.append(CanDeviceOption(label=ctx_label, context=section))

    seen: set = set()

    # 2. python-can auto-detected hardware / SocketCAN interfaces
    try:
        detected = can.detect_available_configs(
            interfaces=AUTODETECT_INTERFACES,
            timeout=timeout,
        )
    except Exception:  # pylint: disable=broad-exception-caught
        detected = []

    for cfg in detected:
        iface = cfg.get("interface")
        channel = cfg.get("channel")
        if not iface or channel is None:
            continue
        channel_str = str(channel)
        key = (iface, channel_str)
        if key in seen:
            continue
        seen.add(key)
        options.append(
            CanDeviceOption(
                label=f"{iface}: {channel_str}",
                interface=iface,
                channel=channel_str,
            )
        )

    # 3. USB / serial ports for SLCAN adapters
    try:
        ports = list(list_ports.comports())
    except Exception:  # pylint: disable=broad-exception-caught
        ports = []

    # Ignore unpopulated legacy serial ports (e.g. motherboard ttyS0..ttyS3)
    usable_ports = [
        p for p in ports if (p.hwid and p.hwid.lower() != "n/a")
    ]
    usable_ports.sort(
        key=lambda p: (not _is_likely_can_port(p), p.device or "")
    )

    for port in usable_ports:
        device = port.device
        if not device:
            continue
        key = ("slcan", device)
        if key in seen:
            continue
        seen.add(key)
        desc = port.description or port.product or ""
        if desc and desc != "n/a" and desc != device:
            port_label = f"slcan: {device} ({desc})"
        else:
            port_label = f"slcan: {device}"
        options.append(
            CanDeviceOption(
                label=port_label,
                interface="slcan",
                channel=device,
                bitrate=500000,
            )
        )

    return options
