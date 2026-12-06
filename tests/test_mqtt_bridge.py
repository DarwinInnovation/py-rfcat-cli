import json
import os
import tempfile
import unittest
from unittest import mock

from rfcat_cli.mqtt_bridge import (
    Bridge,
    CatalogError,
    discovery_messages,
    load_command_catalog,
    parse_tx_topic,
)


EXAMPLE_DIR = os.path.join(os.path.dirname(__file__), "..", "manufacturers")
SENSOR_TOPIC = "homeassistant/sensor/rfcat_bridge_last_result/config"


def _catalog_from(text):
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "m.yaml"), "w", encoding="utf-8") as fh:
            fh.write(text)
        return load_command_catalog(tmp)


class CatalogTests(unittest.TestCase):
    def test_loads_example_manufacturer(self):
        catalog = load_command_catalog(EXAMPLE_DIR)

        self.assertEqual(catalog["example"]["name"], "Example")
        self.assertEqual(catalog["example"]["freq"], 868960000)
        self.assertEqual(catalog["example"]["commands"], {"cmd1": "Command One", "cmd2": "Command Two"})

    def test_desc_defaults_to_name_and_non_yaml_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "fan.yaml"), "w", encoding="utf-8") as fh:
                fh.write("name: Ceiling Fan\ncommands:\n  - name: light\n    code: abc\n")
            with open(os.path.join(tmp, "notes.txt"), "w", encoding="utf-8") as fh:
                fh.write("ignore me")

            catalog = load_command_catalog(tmp)

        self.assertEqual(list(catalog), ["ceiling fan"])
        self.assertEqual(catalog["ceiling fan"]["commands"], {"light": "light"})

    def test_mixed_case_command_keyed_lower_but_keeps_display_name(self):
        catalog = _catalog_from("name: Fan\ncommands:\n  - name: Light\n    code: abc\n")

        self.assertEqual(catalog["fan"]["commands"], {"light": "Light"})

    def test_invalid_files_are_rejected_with_a_clear_error(self):
        cases = {
            "": "expected a mapping",
            "name: Fan\ncommands:\n  - name: off\n    code: abc\n": "quote it",
            "name: Fan\ncommands:\n  - name: a/b\n    code: abc\n": "must not contain",
            "name: Fan\ncommands:\n  - name: a\n": "needs a string 'code'",
            "name: Fan\ncommands:\n  - name: A\n    code: x\n  - name: a\n    code: y\n": "more than once",
            "name: Fan\ncommands:\n  - name: cmd-1\n    code: x\n  - name: cmd_1\n    code: y\n": "clashes",
            "name: Fan\nmodem:\n  modulation: QAM\ncommands: []\n": "QAM",
            "commands: []\n": "manufacturer name",
        }
        for text, message in cases.items():
            with self.subTest(text=text), self.assertRaisesRegex(CatalogError, message):
                _catalog_from(text)


class DiscoveryTests(unittest.TestCase):
    def test_one_button_per_command_plus_result_sensor(self):
        catalog = load_command_catalog(EXAMPLE_DIR)

        messages = dict(discovery_messages(catalog))

        self.assertEqual(
            sorted(messages),
            [
                "homeassistant/button/rfcat_example_cmd1/config",
                "homeassistant/button/rfcat_example_cmd2/config",
                SENSOR_TOPIC,
            ],
        )
        cmd1 = messages["homeassistant/button/rfcat_example_cmd1/config"]
        self.assertEqual(cmd1["name"], "Command One")
        self.assertEqual(cmd1["command_topic"], "rfcat/tx/example/cmd1")
        self.assertEqual(cmd1["availability_topic"], "rfcat/status")
        self.assertEqual(cmd1["device"]["identifiers"], ["rfcat_example"])
        self.assertEqual(cmd1["device"]["model"], "868.96 MHz")
        sensor = messages[SENSOR_TOPIC]
        self.assertEqual(sensor["state_topic"], "rfcat/result")
        self.assertEqual(sensor["value_template"], "{{ value_json.status }}")

    def test_ids_are_slugged_but_topics_keep_lookup_keys(self):
        catalog = {"ceiling fan": {"name": "Ceiling Fan", "freq": None, "commands": {"light": "Light"}}}

        messages = dict(discovery_messages(catalog, topic_prefix="rf", discovery_prefix="ha"))
        payload = messages["ha/button/rfcat_ceiling_fan_light/config"]

        self.assertEqual(payload["command_topic"], "rf/tx/ceiling fan/light")
        self.assertNotIn("model", payload["device"])
        self.assertEqual(messages["ha/sensor/rfcat_bridge_last_result/config"]["state_topic"], "rf/result")


class TopicTests(unittest.TestCase):
    def test_parse_tx_topic(self):
        self.assertEqual(parse_tx_topic("rfcat/tx/example/cmd1"), ("example", "cmd1"))
        self.assertEqual(parse_tx_topic("rfcat/tx/example"), (None, None))
        self.assertEqual(parse_tx_topic("rfcat/tx/a/b/c"), (None, None))
        self.assertEqual(parse_tx_topic("other/tx/a/b"), (None, None))


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.transmit = mock.Mock()
        self.now = 100.0
        self.bridge = Bridge(self.client, load_command_catalog(EXAMPLE_DIR), self.transmit,
                             max_age=5, clock=lambda: self.now)

    def _last_result(self):
        call = self.client.publish.call_args
        self.assertEqual(call.args[0], "rfcat/result")
        self.assertTrue(call.kwargs["retain"])
        return json.loads(call.args[1])

    def test_on_connect_publishes_discovery_subscribes_and_goes_online(self):
        self.bridge.on_connect(self.client, None, None, mock.Mock(is_failure=False))

        topics = [c.args[0] for c in self.client.publish.call_args_list]
        self.assertIn("homeassistant/button/rfcat_example_cmd1/config", topics)
        self.assertIn(SENSOR_TOPIC, topics)
        self.assertEqual(topics[-1], "rfcat/status")
        self.assertEqual(self.client.publish.call_args_list[-1].args[1], "online")
        self.client.subscribe.assert_called_once_with("rfcat/tx/+/+", qos=1)

    def test_on_message_queues_live_presses_only(self):
        self.bridge.on_message(self.client, None, mock.Mock(topic="rfcat/tx/example/cmd1", retain=False))
        self.bridge.on_message(self.client, None, mock.Mock(topic="rfcat/status", retain=False))
        with self.assertLogs(level="WARNING"):
            self.bridge.on_message(self.client, None, mock.Mock(topic="rfcat/tx/example/cmd2", retain=True))

        self.transmit.assert_not_called()
        self.assertEqual(self.bridge.jobs.get_nowait(), ("example", "cmd1", 100.0))
        self.assertTrue(self.bridge.jobs.empty())

    def test_process_transmits_known_command(self):
        self.bridge.process_one("example", "cmd1", queued_at=99.0)

        self.transmit.assert_called_once_with("example", "cmd1")
        self.assertEqual(self._last_result()["status"], "sent")

    def test_process_matches_command_case_insensitively(self):
        self.bridge.process_one("Example", "CMD1")

        self.transmit.assert_called_once_with("Example", "CMD1")

    def test_process_drops_stale_press(self):
        self.bridge.process_one("example", "cmd1", queued_at=90.0)

        self.transmit.assert_not_called()
        self.assertEqual(self._last_result()["status"], "dropped")

    def test_process_rejects_unknown_command(self):
        self.bridge.process_one("example", "nope")

        self.transmit.assert_not_called()
        self.assertEqual(self._last_result()["status"], "error")

    def test_process_reports_transmit_failure(self):
        self.transmit.side_effect = RuntimeError("tx CLI failed (1)")

        with self.assertLogs(level="ERROR"):
            self.bridge.process_one("example", "cmd1")

        self.assertEqual(self._last_result()["error"], "tx CLI failed (1)")

    def test_worker_survives_unexpected_error(self):
        self.client.publish.side_effect = [RuntimeError("broker gone"), None]
        self.bridge.jobs.put(("example", "cmd1", 100.0))
        self.bridge.jobs.put(("example", "cmd2", 100.0))

        with mock.patch.object(self.bridge.jobs, "get", side_effect=[*self.bridge.jobs.queue, SystemExit]), \
                self.assertLogs(level="ERROR"), self.assertRaises(SystemExit):
            self.bridge.worker()

        self.assertEqual(self.transmit.call_count, 2)


if __name__ == "__main__":
    unittest.main()
