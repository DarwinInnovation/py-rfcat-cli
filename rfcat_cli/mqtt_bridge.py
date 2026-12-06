"""MQTT bridge exposing manufacturer commands to Home Assistant.

Each command in the manufacturer YAML files becomes a Home Assistant
``button`` entity via MQTT discovery. Pressing the button publishes to
``<prefix>/tx/<manufacturer>/<command>``; the bridge then transmits by
running ``rfcat-tx-cmd`` in a subprocess, exactly like the HTTP service, so
the dongle is only held for the duration of a transmission.
"""

import argparse
import json
import logging
import os
import queue
import re
import socket
import threading
import time

import yaml

from .manufacturer import Manufacturer
from .service import DEFAULT_TX_CLI_PATH, transmit_via_cli
from .tx import DEFAULT_MANUFACTURER_DIR


DEFAULT_TOPIC_PREFIX = "rfcat"
DEFAULT_DISCOVERY_PREFIX = "homeassistant"
PAYLOAD_ONLINE = "online"
PAYLOAD_OFFLINE = "offline"
# Presses older than this when they reach the radio are dropped, not sent late.
DEFAULT_MAX_AGE = 5.0
_MQTT_WILDCARDS = re.compile(r"[/+#]")


class CatalogError(ValueError):
    """A manufacturer YAML file the bridge can't use."""


def _slug(value):
    return re.sub(r"[^a-z0-9_]+", "_", str(value).lower()).strip("_")


def _check_name(path, kind, name):
    if not isinstance(name, str) or not name.strip():
        # YAML 1.1 turns bare on/off/yes/no into booleans.
        raise CatalogError(f"{path}: {kind} name {name!r} must be a non-empty string; quote it in the YAML")
    if _MQTT_WILDCARDS.search(name):
        raise CatalogError(f"{path}: {kind} name {name!r} must not contain '/', '+' or '#'")


def load_command_catalog(manufacturer_dir=DEFAULT_MANUFACTURER_DIR, manu_path=None):
    """Read and validate manufacturer YAML.

    Returns ``{manufacturer_key: {"name", "freq", "commands": {cmd_key: desc}}}``.
    Both keys are lower-cased, matching how ``transmit_command`` looks them up.
    Each file is also parsed by ``Manufacturer`` so a bad modulation or code
    fails at start-up rather than on the first press. The radio is not touched.
    """
    paths = []
    if manu_path:
        paths.append(manu_path)
    else:
        for entry in sorted(os.scandir(manufacturer_dir), key=lambda e: e.name):
            if entry.name.endswith(".yaml") and entry.is_file():
                paths.append(entry.path)

    catalog = {}
    unique_ids = {}
    for path in paths:
        with open(path, "r", encoding="utf-8") as infile:
            cfg = yaml.safe_load(infile)
        if not isinstance(cfg, dict):
            raise CatalogError(f"{path}: expected a mapping with 'name' and 'commands'")
        _check_name(path, "manufacturer", cfg.get("name"))
        key = cfg["name"].lower()
        if key in catalog:
            raise CatalogError(f"{path}: manufacturer {cfg['name']!r} is defined more than once")

        cmds = cfg.get("commands") or []
        if not isinstance(cmds, list) or not all(isinstance(c, dict) for c in cmds):
            raise CatalogError(f"{path}: 'commands' must be a list of mappings")
        commands = {}
        for cmd in cmds:
            _check_name(path, "command", cmd.get("name"))
            if not isinstance(cmd.get("code"), str):
                raise CatalogError(f"{path}: command {cmd['name']!r} needs a string 'code'")
            cmd_key = cmd["name"].lower()
            if cmd_key in commands:
                raise CatalogError(f"{path}: command {cmd['name']!r} is defined more than once (names ignore case)")
            unique_id = _unique_id(key, cmd_key)
            if unique_id in unique_ids:
                raise CatalogError(f"{path}: command {cmd['name']!r} clashes with {unique_ids[unique_id]!r}; rename one")
            unique_ids[unique_id] = f"{cfg['name']}/{cmd['name']}"
            commands[cmd_key] = cmd.get("desc", cmd["name"])

        try:
            Manufacturer(cfg)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise CatalogError(f"{path}: {exc}") from exc

        catalog[key] = {
            "name": cfg["name"],
            "freq": (cfg.get("radio") or {}).get("freq"),
            "commands": commands,
        }
    return catalog


def _unique_id(manu_key, cmd_key):
    return f"rfcat_{_slug(manu_key)}_{_slug(cmd_key)}"


def discovery_messages(catalog, topic_prefix=DEFAULT_TOPIC_PREFIX, discovery_prefix=DEFAULT_DISCOVERY_PREFIX):
    """Yield ``(topic, payload_dict)`` HA MQTT discovery configs.

    One button per command, plus a "Last transmission" sensor fed by ``<prefix>/result``.
    """
    availability_topic = f"{topic_prefix}/status"
    for manu_key, manu in catalog.items():
        device = {
            "identifiers": [f"rfcat_{_slug(manu_key)}"],
            "name": manu["name"],
            "manufacturer": "RFCat",
        }
        if manu["freq"]:
            device["model"] = f"{manu['freq'] / 1e6:g} MHz"
        for cmd, desc in manu["commands"].items():
            unique_id = _unique_id(manu_key, cmd)
            payload = {
                "name": desc,
                "unique_id": unique_id,
                "command_topic": f"{topic_prefix}/tx/{manu_key}/{cmd}",
                "payload_press": "PRESS",
                "availability_topic": availability_topic,
                "payload_available": PAYLOAD_ONLINE,
                "payload_not_available": PAYLOAD_OFFLINE,
                "device": device,
            }
            yield f"{discovery_prefix}/button/{unique_id}/config", payload

    yield f"{discovery_prefix}/sensor/rfcat_bridge_last_result/config", {
        "name": "Last transmission",
        "unique_id": "rfcat_bridge_last_result",
        "state_topic": f"{topic_prefix}/result",
        "value_template": "{{ value_json.status }}",
        "json_attributes_topic": f"{topic_prefix}/result",
        "availability_topic": availability_topic,
        "payload_available": PAYLOAD_ONLINE,
        "payload_not_available": PAYLOAD_OFFLINE,
        "icon": "mdi:radio-tower",
        "device": {"identifiers": ["rfcat_bridge"], "name": "RFCat Bridge", "manufacturer": "RFCat"},
    }


def parse_tx_topic(topic, topic_prefix=DEFAULT_TOPIC_PREFIX):
    """Return ``(manufacturer, command)`` for ``<prefix>/tx/<m>/<c>``, else ``(None, None)``."""
    base = f"{topic_prefix}/tx/"
    if not topic.startswith(base):
        return None, None
    parts = topic[len(base):].split("/")
    if len(parts) != 2 or not all(parts):
        return None, None
    return parts[0], parts[1]


class Bridge:
    """Glue between an MQTT client and a serialised transmit worker."""

    def __init__(self, client, catalog, transmit, topic_prefix=DEFAULT_TOPIC_PREFIX,
                 discovery_prefix=DEFAULT_DISCOVERY_PREFIX, max_age=DEFAULT_MAX_AGE, clock=time.monotonic):
        self.client = client
        self.catalog = catalog
        self.transmit = transmit
        self.topic_prefix = topic_prefix
        self.discovery_prefix = discovery_prefix
        self.max_age = max_age
        self.clock = clock
        self.jobs = queue.Queue()

    def on_connect(self, client, _userdata, _flags, reason_code, _properties=None):
        if getattr(reason_code, "is_failure", False):
            logging.error("MQTT connect failed: %s", reason_code)
            return
        logging.info("Connected to MQTT broker")
        for topic, payload in discovery_messages(self.catalog, self.topic_prefix, self.discovery_prefix):
            client.publish(topic, json.dumps(payload), qos=1, retain=True)
        client.subscribe(f"{self.topic_prefix}/tx/+/+", qos=1)
        client.publish(f"{self.topic_prefix}/status", PAYLOAD_ONLINE, qos=1, retain=True)

    def on_message(self, _client, _userdata, msg):
        manufacturer, command = parse_tx_topic(msg.topic, self.topic_prefix)
        if manufacturer is None:
            return
        if msg.retain:
            # A retained press would re-fire on every reconnect; only live presses transmit.
            logging.warning("Ignoring retained message on %s; clear it with an empty retained publish", msg.topic)
            return
        # Queue rather than transmit inline so the MQTT network loop keeps running.
        self.jobs.put((manufacturer, command, self.clock()))

    def process_one(self, manufacturer, command, queued_at=None):
        result = {"manufacturer": manufacturer, "command": command}
        known = self.catalog.get(manufacturer.lower(), {}).get("commands", {})
        age = None if queued_at is None else self.clock() - queued_at
        if command.lower() not in known:
            result.update(status="error", error="unknown manufacturer or command")
        elif age is not None and age > self.max_age:
            # Typically presses that piled up while the dongle was missing or wedged.
            result.update(status="dropped", error=f"waited {age:.0f}s for the radio")
        else:
            try:
                self.transmit(manufacturer, command)
                result["status"] = "sent"
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logging.exception("Transmit failed")
                result.update(status="error", error=str(exc))
        logging.info("tx %s/%s: %s", manufacturer, command, result["status"])
        result["time"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        # Retained so the HA sensor shows the last result after a restart.
        self.client.publish(f"{self.topic_prefix}/result", json.dumps(result), qos=1, retain=True)
        return result

    def worker(self):
        while True:
            job = self.jobs.get()
            try:
                self.process_one(*job)
            except Exception:  # pylint: disable=broad-exception-caught
                # Never let one bad job kill the worker while status still says online.
                logging.exception("Unexpected error handling %s", job)
            finally:
                self.jobs.task_done()


def main():
    import paho.mqtt.client as mqtt  # pylint: disable=import-outside-toplevel

    parser = argparse.ArgumentParser(description="Expose RFCat commands to Home Assistant over MQTT")
    parser.add_argument("--mqtt-host", default="localhost")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--mqtt-user", default=os.environ.get("RFCAT_MQTT_USER"))
    parser.add_argument("--mqtt-password", default=os.environ.get("RFCAT_MQTT_PASSWORD"),
                        help="defaults to $RFCAT_MQTT_PASSWORD")
    parser.add_argument("--mqtt-tls", action="store_true", help="connect to the broker over TLS")
    parser.add_argument("--topic-prefix", default=DEFAULT_TOPIC_PREFIX)
    parser.add_argument("--discovery-prefix", default=DEFAULT_DISCOVERY_PREFIX)
    parser.add_argument("-d", "--dir", default=DEFAULT_MANUFACTURER_DIR,
                        help="directory containing manufacturer YAML files")
    parser.add_argument("-m", "--manu", help="use a single manufacturer file")
    parser.add_argument("--tx-cli", default=str(DEFAULT_TX_CLI_PATH))
    parser.add_argument("--tx-timeout", type=int, default=30)
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE,
                        help="drop presses that waited longer than this many seconds for the radio")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    try:
        catalog = load_command_catalog(args.dir, args.manu)
    except CatalogError as exc:
        parser.exit(2, f"error: {exc}\n")
    logging.info("Loaded %d manufacturer(s), %d command(s)", len(catalog),
                 sum(len(m["commands"]) for m in catalog.values()))

    def _transmit(manufacturer, command):
        transmit_via_cli(manufacturer, command, manufacturer_dir=args.dir, manu_path=args.manu,
                         cli_path=args.tx_cli, timeout=args.tx_timeout)

    # Unique per host/process so two bridges don't keep disconnecting each other.
    client_id = f"rfcat-mqtt-bridge-{socket.gethostname()}-{os.getpid()}"
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    if args.mqtt_tls:
        client.tls_set()
    if args.mqtt_user:
        client.username_pw_set(args.mqtt_user, args.mqtt_password)
    client.will_set(f"{args.topic_prefix}/status", PAYLOAD_OFFLINE, qos=1, retain=True)

    bridge = Bridge(client, catalog, _transmit, args.topic_prefix, args.discovery_prefix, max_age=args.max_age)
    client.on_connect = bridge.on_connect
    client.on_message = bridge.on_message

    threading.Thread(target=bridge.worker, daemon=True).start()
    # connect_async + retry_first_connection: keep retrying if the broker starts after us.
    client.connect_async(args.mqtt_host, args.mqtt_port)
    client.loop_forever(retry_first_connection=True)


if __name__ == "__main__":
    main()
