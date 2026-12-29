# UniFi Presence

UniFi Presence is a custom Home Assistant integration that uses your UniFi controller's client list to tell whether a device is home or away. It creates one `device_tracker` entity for each client you choose. You can use these trackers in automations or assign them to people.

You can track wired and wireless clients, including devices that are currently offline but still appear in UniFi's client list. For access points, switches, network controls, and sensors, use the official [UniFi Network integration](https://www.home-assistant.io/integrations/unifi/).

> **Upgrading to UniFi Network 11?** [Reload your existing entry](#unifi-network-11-site-identity-changes) to keep your tracker IDs and automations. **Do not delete and re-add it.**

## Requirements

- Home Assistant 2026.12.2 or later with Python 3.14.5 or later
- A UniFi Network controller (UniFi OS or legacy)
- A **local UniFi account** with permission to view clients on the site. UniFi cloud sign-in (SSO) won't work.

## Installation

### Marketplace (recommended)

Home Assistant 2026.11 introduced the [Marketplace](https://www.home-assistant.io/integrations/marketplace/), which replaces HACS. If you installed UniFi Presence through HACS, the Marketplace takes over updates automatically. You can skip installation.

1. As a Home Assistant administrator, go to **Settings** → **Marketplace**.
2. Search for **UniFi Presence**. If it doesn't appear, select **Add from link**, enter `https://github.com/djchen/ha-unifi-presence`, and select **Add**. Connect GitHub if prompted.
3. Open **UniFi Presence**, select **Install**, review the version, and confirm.
4. Restart Home Assistant if prompted.

### Manual installation

1. Download **Source code (zip)** from the [latest release](https://github.com/djchen/ha-unifi-presence/releases/latest) and extract it.
2. Copy the extracted `custom_components/unifi_presence` folder into `config/custom_components/` on your Home Assistant system. Check that `config/custom_components/unifi_presence/manifest.json` exists.
3. Restart Home Assistant.

## Configuration

Set up one entry per UniFi site in the Home Assistant interface. Each entry connects to a single controller.

1. If setup didn't open after installation, go to **Settings** → **Devices & services** → **Add integration** and select **UniFi Presence**.
2. Enter the controller's hostname or IP address and port (usually `443` for UniFi OS or `8443` for legacy controllers).
3. Enter your local UniFi username and password. Leave **Verify SSL certificate** enabled unless the controller uses a self-signed or otherwise untrusted certificate.
4. If your account can access multiple sites, choose the site to track.
5. Under **Known devices**, select at least one client and submit the form.

### Options

Go to **Settings** → **Devices & services** → **UniFi Presence** and select **Configure** for your site.

| Setting | What it controls | Default | Minimum |
| --- | --- | --- | --- |
| **Tracked devices** | Which clients have tracker entities | Your selection | 1 device |
| **Seconds before marking as away** | How long a tracker stays in its zone after UniFi last saw the client | 60 seconds | 1 second |
| **Fallback poll interval (seconds)** | How often the integration checks the controller for updates over REST | 300 seconds | 60 seconds |

**Deselecting a device and saving removes its tracker entity.** If a client temporarily disappears from UniFi, leave it selected to keep its tracker.

### Reconfigure

To change the host, port, credentials, or SSL verification, open the site's **⋮** menu and select **Reconfigure**. Home Assistant checks that the new settings still reach the same site, saves them, and schedules a reload. You can't switch sites here.

If the controller rejects your saved credentials, open the reauthentication notification in Home Assistant and enter the updated local username and password.

## How presence works

UniFi Presence receives real-time client updates over a WebSocket (`sta:sync`). It also polls the controller over REST every five minutes by default. If the WebSocket disconnects, polling continues while the integration reconnects.

If the controller is unreachable during setup, or a poll fails to reach it while the WebSocket is offline, a warning appears under **Settings** → **System** → **Repairs**. It clears automatically when setup succeeds, polling recovers, or the WebSocket delivers a new message.

The away timer starts from the most recent `last_seen` timestamp UniFi reports. For example, if UniFi last saw your phone at 10:00:00 and the threshold is 60 seconds, the tracker changes to `not_home` at 10:01:00 unless a newer update arrives. It doesn't wait for the next poll.

| Tracker state | What it means |
| --- | --- |
| `home` or another zone name | UniFi saw the client within the away threshold. Home Assistant places it in its [associated zone](#associated-zone). |
| `not_home` | The timer expired or UniFi has no recent record of the client. The tracker is still available. |
| `unavailable` | The integration couldn't refresh client data. This affects all trackers for the entry until updates succeed again. |

### Entities

Find your trackers under **Settings** → **Devices & services** → **Entities**. They appear only in the entity registry. UniFi Presence doesn't create a separate Home Assistant device for each client.

Each tracker uses the UniFi client name when available (for example, `Dan's iPhone`). Its unique ID combines the site ID and the client's MAC address. While available, the tracker exposes these attributes:

| Attribute | Value |
| --- | --- |
| `source_type` | `router` |
| `tracking_type` | `connection` |
| `mac` | The client's MAC address |
| `in_zones` | The associated zone and any enclosing zones, listed by entity ID. Empty when away. |

### Associated zone

Home Assistant treats these entities as [connection trackers](https://www.home-assistant.io/integrations/device_tracker/#connection-trackers). The default zone is **Home** (`zone.home`).

To change a tracker's zone, select it under **Entities**, open its settings (gear icon), choose an **Associated zone**, and select **Update**. The change takes effect immediately. For example, a tracker assigned to **Office** (`zone.office`) reports `Office` while present and `not_home` when away.

## Examples

### Track a person

Go to **Settings** → **People**, select a person, and add their phone's tracker. Home Assistant can use it alongside a GPS tracker to determine the [person's location](https://www.home-assistant.io/integrations/person/).

### Automations

Both examples use the default **Home** zone. Paste each example into a separate automation's YAML editor and replace the entity and area IDs with your own.

#### Turn on the lights when your phone comes home

```yaml
alias: "Turn on lights when I arrive"
triggers:
  - trigger: state
    entity_id: device_tracker.my_phone
    to: "home"
actions:
  - action: light.turn_on
    target:
      area_id: living_room
```

#### Lock the front door when both phones are away

The door locks only when both trackers report `not_home`. If either tracker is `unavailable`, the condition fails.

```yaml
alias: "Lock the front door when both phones are away"
triggers:
  - trigger: state
    entity_id:
      - device_tracker.alice_phone
      - device_tracker.bob_phone
    to: "not_home"
conditions:
  - condition: state
    entity_id:
      - device_tracker.alice_phone
      - device_tracker.bob_phone
    state: "not_home"
actions:
  - action: lock.lock
    target:
      entity_id: lock.front_door
```

## UniFi Network 11 site identity changes

UniFi Network 11 can change a site's internal ID. After upgrading, go to **Settings** → **Devices & services** → **UniFi Presence** and select **⋮** → **Reload** for the existing site, or restart Home Assistant. **Do not delete and re-add the entry.**

During setup, UniFi Presence checks the site ID and updates existing tracker records in place. This preserves entity IDs, links to people and automations, associated zones, and hidden or disabled settings. It also covers retained trackers that are no longer selected.

### Recovery troubleshooting

**“Settings saved; reload scheduled”** means Home Assistant saved your connection settings. Recovery finishes only after Home Assistant unloads the entry and verifies the site during setup. The saved settings still apply to future connections if the reload fails.

| What happened | What to do |
| --- | --- |
| Home Assistant couldn't connect or verify the site during setup | Wait for Home Assistant to retry setup automatically. |
| Another entry or entity already uses the new ID | Check which entry or tracker belongs to the site. Resolve the conflict, then reload the existing entry. UniFi Presence won't merge or delete records automatically. |
| Home Assistant couldn't unload the entry | Fix the unload error and **restart Home Assistant**. Another reload won't recover the entry. The old trackers stay active with their original IDs. |
| The entry is disabled | Enable it so setup can run. |
| Home Assistant blocks a new entry for this site | Reuse the existing entry. Duplicate checks include disabled entries and entries that failed to unload. |

### Recovery behavior and limitations

- Recovery runs only during setup. Reauthentication can trigger it by scheduling a reload. Polls, WebSocket reconnects, and a controller upgrade alone don't trigger it.
- The controller must no longer list the old site ID. Exactly one site must match the saved short name, and its new ID must be a UUID. If there's no eligible match, tracking continues with the existing ID.
- If you use **Reconfigure** during recovery, keep the saved host and port exactly as they are. Even an alias for the same host won't match.
- A replacement controller or a recreated site at the same address can look identical. The name and address alone can't verify the physical controller.
- UniFi Presence keeps the old ID so it can finish updating trackers after an interrupted save. Automatic recovery doesn't cover firmware downgrades, duplicate merging, or history repair.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| “Unable to connect to the UniFi controller” | Check that Home Assistant can reach the host and port. Legacy controllers usually use port `8443`. |
| “Invalid username or password” | Use a local UniFi account. Check the saved credentials if Home Assistant asks you to sign in again. |
| A device is missing from the list | Check that it has connected to the selected site and appears in UniFi **Client Devices**. |
| “Could not fetch clients from this site” | Verify that the account can access the site and read its client list. |
| A tracker stays home too long | Check when UniFi last saw the device. Shorten the away threshold if you want a faster response. |
| A tracker goes away while the device is still home | Check that UniFi still sees the client and that the controller and Home Assistant clocks agree. Increase the away threshold if updates arrive too far apart. |
| The WebSocket frequently disconnects | Check the network between Home Assistant and the controller. Polling continues during reconnection. |
| All trackers for a site are `unavailable` | Check controller connectivity and credentials. Trackers recover automatically after a successful refresh. |

If the problem persists, [download diagnostics](#diagnostics), review them for sensitive information, and [open a GitHub issue](https://github.com/djchen/ha-unifi-presence/issues).

### Debug logging safety

Enable debug logging for **UniFi Presence** only. This leaves the `aiounifi` library's log level unchanged.

**Avoid global `DEBUG` logging and `DEBUG` logging for `aiounifi`.** The library can log passwords, authentication headers, and session cookies, including unrelated cookies from a shared session. Other integrations can also enable `aiounifi` debug logging.

Remove persistent debug overrides and restart Home Assistant or reset the active log levels. Review logs before sharing them. If logs exposed credentials or tokens, rotate the credentials and invalidate the affected sessions.

### Diagnostics

Go to **Settings** → **Devices & services** → **UniFi Presence**, open the site's **⋮** menu, and select **Download diagnostics**.

The file includes configuration settings, tracker counts and states, the away threshold and poll interval, WebSocket status, and the number of active away timers. It masks the host, username, and password but leaves the last three octets of each MAC address visible.

### System health

Home Assistant's system health report lists controller hosts and sites, the total number of tracked devices, and the number of active WebSocket connections. It also shows how many entries are configured, how many are loaded, and how many had a successful last poll.

## Removal

Go to **Settings** → **Devices & services** → **UniFi Presence**. Open the site's **⋮** menu, select **Delete**, and confirm. This removes the entry and all its tracker entities.

## Development

### Setup

Install [uv](https://docs.astral.sh/uv/), then run these commands from the repository root. CI uses uv `0.13.7` and the Python version in [`.python-version`](.python-version).

```bash
uv sync --locked
uv run --locked --no-sync prek install
```

`uv run` uses the project environment without manual activation. Keep `package = false` in `[tool.uv]` because editable installs interfere with Home Assistant's custom component discovery.

The minimum `pytest-homeassistant` version matches the Home Assistant requirement (`2026.12.2`). When upgrading the test package, regenerate `uv.lock` and keep the Home Assistant version it pins.

### Checks

Run the hooks before the test suite. They include spell checking, Ruff linting and formatting, and strict mypy checks. The full test suite requires at least 98% coverage.

```bash
uv run --locked --no-sync prek run --all-files
uv run --locked --no-sync pytest tests/ -v
```

To run the Python checks individually:

```bash
uv run --locked --no-sync ruff check .
uv run --locked --no-sync ruff format --check .
uv run --no-config --locked --no-sync mypy --strict custom_components/unifi_presence/
```

## License

[Apache License 2.0](LICENSE.md)
