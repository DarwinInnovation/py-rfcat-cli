# RFCat Transmitter

Turns the commands in your RFCat manufacturer YAML files into Home Assistant
buttons. Pressing a button transmits that command through a YARD Stick One (or
other RFCat / CC1111 dongle) plugged into the Home Assistant machine.

## Requirements

- Home Assistant OS or Supervised (add-ons are not available on Container or Core installs).
- The Mosquitto broker add-on and the MQTT integration.
- A YARD Stick One or other RFCat dongle on a USB port of the HA machine.

## Setup

1. Add this repository to the add-on store
   (Settings → Add-ons → Add-on store → ⋮ → Repositories):
   `https://github.com/DarwinInnovation/py-rfcat-cli`
2. Install **RFCat Transmitter** and start it.
3. On first start it creates `manufacturers/` in the add-on's config folder
   (`/addon_configs/<id>_rfcat_transmitter/` from the File editor or Samba add-on)
   containing `example.yaml`. Replace it with your own manufacturer files and
   restart the add-on.

Each command appears as a button on a device named after its manufacturer.

## Manufacturer files

Same format as `manufacturers/example.yaml` in the repository. The add-on checks
every file at start-up and refuses to start, naming the file and problem, if:

- a manufacturer or command name isn't a string. Quote names that YAML would read
  as booleans, such as `"on"`, `"off"`, `"yes"` and `"no"`;
- a name contains `/`, `+` or `#` (they can't appear in MQTT topics);
- a command has no `code`, or a modulation is unknown;
- two commands differ only by case or punctuation (`Light`/`light`, `cmd-1`/`cmd_1`),
  or two files use the same manufacturer name.

Command names are matched case-insensitively.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `manufacturers_dir` | `/config/manufacturers` | Folder of manufacturer YAML files inside the add-on. |
| `topic_prefix` | `rfcat` | MQTT topics: `<prefix>/tx/<manufacturer>/<command>`, `<prefix>/status`, `<prefix>/result`. |
| `discovery_prefix` | `homeassistant` | HA MQTT discovery prefix. |
| `tx_timeout` | `30` | Seconds before a transmission is treated as failed. |
| `verbose` | `false` | Debug logging. |

## MQTT topics

- `<prefix>/tx/<manufacturer>/<command>`: any payload transmits the command.
  Retained messages are ignored, so a stray retained press can't re-fire on every reconnect.
- `<prefix>/status`: `online` / `offline` (buttons become unavailable when offline).
- `<prefix>/result` (retained): JSON per transmission, e.g. `{"manufacturer": "example", "command": "cmd1", "status": "sent", "time": "..."}`.
  `status` is `sent`, `error` or `dropped`. It feeds the **Last transmission** sensor on the
  *RFCat Bridge* device, so failures show up in HA and can trigger automations.

## Notes

- Transmissions are queued and sent one at a time. Each one runs `rfcat-tx-cmd`
  in a fresh process, so a stuck dongle doesn't wedge the add-on.
- A press that waits more than 5 seconds for the radio (for example while the dongle
  is unplugged and each attempt runs into `tx_timeout`) is dropped rather than sent late.
- If transmissions start failing, check the Last transmission sensor's `error`
  attribute, then unplug and replug the dongle.
- TLS to the broker is used when the Supervisor reports the MQTT service as SSL.
- Buttons for commands you remove from the YAML are not deleted automatically
  yet; delete them from the MQTT device page.
