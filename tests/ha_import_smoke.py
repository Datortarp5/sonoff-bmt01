"""Import the complete integration using real HA APIs, without Bluetooth I/O.

Run in CI with the minimum supported Home Assistant installed. Bluetooth's
manifest requirements are installed separately because HA loads them on demand.
"""

import importlib
import json
from pathlib import Path
import subprocess
import sys

import homeassistant


components = Path(homeassistant.__file__).parent / "components"
visited = set()
requirements = []


def collect_requirements(domain):
    """Include required integrations such as USB discovery, as HA itself does."""
    if domain in visited:
        return
    visited.add(domain)
    manifest = json.loads((components / domain / "manifest.json").read_text())
    for dependency in manifest.get("dependencies", []):
        collect_requirements(dependency)
    requirements.extend(manifest.get("requirements", []))


collect_requirements("bluetooth_adapters")
subprocess.check_call([sys.executable, "-m", "pip", "install", *requirements])
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
importlib.import_module("custom_components.sonoff_bmt01")
for module in (
    "config_flow", "diagnostics", "sensor", "binary_sensor",
    "select", "number", "button",
):
    importlib.import_module(f"custom_components.sonoff_bmt01.{module}")
print("All integration platforms import with the minimum supported Home Assistant")

