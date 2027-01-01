# KEBA P40 Wallbox for Home Assistant

A custom integration for the **KEBA KeContact P40 and P40 Pro** wallboxes. It talks to the wallbox's local REST API. Nothing goes through the KEBA cloud, with one exception you can switch off: for the **Firmware** update entity the wallbox itself asks KEBA's update portal once a day.

This is a community project and is not affiliated with KEBA.

## Which KEBA integration to use

- **P30, P20 and other models with the UDP interface:** Home Assistant's built-in Keba integration or [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba).
- **P40 and P40 Pro:** this integration, or [Rschmidt79/home-assistant-keba-p40](https://github.com/Rschmidt79/home-assistant-keba-p40). Both use the same local REST API and can be installed side by side, but only one should talk to a wallbox.

What this one does that the other (as of its version 0.2.8) does not:

- It shows the firmware updates KEBA offers and can install them, as the KEBA app does.
- It sets the installation's "maximum available current", up to the wallbox's own limit. The other one limits the current through a charging profile, up to 16 A and only with a single wallbox.
- It takes the charging limit as a power in kW too, as the KEBA app does.
- Its start and stop buttons, the "In service" switch and the power limit are on from the start (the limit in A and the lock are not). The other one's start, stop, availability and current limit controls are switched off until you enable them.
- It can restart the wallbox and, on socket models, unlock the socket.
- It can start charging with an RFID tag.
- It polls every 15 seconds instead of every 5.
- It takes over P40 setups from version 4 of this repository.

What the other one has and this one leaves out: a pause button (experimental, switched off by default). It writes a 0 A charging profile, which KEBA's API description does not cover. Here, "Stop charging" ends the session and "Start charging" opens a new one.

Both discover the wallbox on the network, check its certificate, name the fault in the wallbox's error code and offer a diagnostics download.

## What you get

- Sensors for status, charging power, session and total energy, currents and voltages per phase, offered current, temperature and the current session
- Binary sensors for plugged in, charging and session active
- Buttons **Start charging** and **Stop charging**, like the ones in the KEBA app. Start opens a charging session, with your RFID tag if you stored one. Stop ends it. What the wallbox is doing shows on the status, charging and session sensors
- A switch **In service**. Off takes the wallbox out of service: nobody can start a session until you switch it on again, and the status reads "out of service"
- A number **Charging power limit** in kW, as in the KEBA app. It **writes** the installation's "maximum available current" to the wallbox, the same setting the app changes, and the wallbox keeps it until it is changed again. The power is the current times the nominal voltage times the phases in use. It is shown and set to one decimal place. A power you enter sets the most whole amperes that stay within it, going by the power as it is shown (the 11.0 kW shown for 16 A, 11.04 kW, sets 16 A again). The one exception is the bottom of the range: the wallbox offers no less than 6 A, so the lowest value sets 6 A even where that is up to 0.1 kW more (1.3 kW on one phase of 230 V sets 6 A, shown as 1.4 kW)
- The same limit in A, as **Charging current limit** under Configuration. Changing one moves the other. Setups from before version 5.4 have it switched on, new ones switch it on in the entity's settings. An action that sets numbers on the wallbox as a whole device or area reaches the power limit, not this one
- Buttons to refresh, to **restart the wallbox** and, on socket models, to unlock the socket
- An update entity **Firmware**, as in the KEBA app. Once a day the wallbox asks KEBA's portal whether there is a newer software package, and Home Assistant shows the installed version, the offered one and KEBA's description. **Install** has the wallbox download, verify and install it; the wallbox restarts when it is done, so it is refused while a charging session is open. While the wallbox is away for that restart the entity keeps showing the update in progress instead of going unavailable, and it shows the new version once the wallbox is back. The wallbox needs its internet connection for both. Disable the entity and the integration never has the wallbox contact KEBA
- Setups from before version 5.4 keep their lock: unlocking starts a session, locking stops it, as the two buttons do. New setups have it switched off, and version 6 removes it
- A sensor **Error** that names the fault in the wallbox's error code (ground failure, high temperature, overcurrent and so on), with where it is, how severe it is and what KEBA advises. The names are KEBA's own, from its P40 Modbus guide, which lists the same codes; a code it does not list shows as "Unknown error". The raw code stays available as a disabled sensor
- The firmware version on the device page is the wallbox's software package, the one the KEBA app shows and an update replaces. The firmware of its base I/O, metering and safety boards and the version of its REST API are diagnostic sensors, disabled by default
- The device page names the model as KEBA's catalogue does (for example "KeContact P40 Black (11kW-3phase | cable 6m | BLE-WLAN | RFID | MID)") and keeps KEBA's product key as the model ID. It also shows the serial number, the hardware revision and the MAC addresses of the wallbox's network interfaces, which lets Home Assistant show the wallbox as one device with other integrations that know it by that address
- A sensor **Session ended by** that says in plain words why the last session ended (car unplugged, firmware update, power loss and so on); disabled by default, like the other session details
- A diagnostics download on the integration's page, without the password, the RFID tags, the address, the serial number and the name you gave the wallbox

Per-phase currents and voltages, session details and other diagnostic entities are disabled by default. Enable them on the device page.

The RFID tag sensor is one of them. If you enable it, the ID of the card that started a session is stored in Home Assistant's history, where every user can read it.

The integration polls every 15 seconds, backs off when the wallbox does not answer, and reuses its login. Polling a P40 harder than that is what makes its REST API answer HTTP 500 after a few days.

The requests themselves are made by [keba-kecontact-p40](https://github.com/lpostiglione/keba-kecontact-p40), a Python library for the P40's REST API that Home Assistant installs with the integration.

## Tested hardware

| Wallbox | Software package | REST API | Tried |
| --- | --- | --- | --- |
| KC-P40-16EU0-C6S1AM00 (P40, 16 A, fixed cable) | 1.5.4 | 2.5.1 | All sensors, the lock without an RFID tag, writing the current limit, the update check, and the certificate check. The power limit was compared with the wallbox's own values (16 A on three phases of 230 V: 11.04 kW) |
| The same wallbox | 1.6.0 | 2.6.0 | Installing the update from Home Assistant (1.5.4 to 1.6.0), and the sensors after it |

Not tried on a wallbox yet: the "In service" switch, the start and stop buttons (they send what the lock sends), the restart button, the socket unlock button (needs a socket model), starting with an RFID tag, network discovery, a P40 Pro, and an installation with several wallboxes. They follow KEBA's API description. Please [open an issue](https://github.com/lpostiglione/homeassistant-keba/issues) with your model and firmware if one of them does or does not work for you.

<!-- ha-marketplace:exclude-start -->
## Install

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=lpostiglione&repository=homeassistant-keba&category=integration)

Needs Home Assistant 2026.10 or newer.

1. Open the Marketplace (HACS on older Home Assistant versions) and search for **KEBA P40 Wallbox**.
2. Download it and restart Home Assistant.

If the search does not find it, choose **Custom repositories** there first and add `https://github.com/lpostiglione/homeassistant-keba` as an **Integration**.

To install by hand, copy `custom_components/keba_kecontact_p40` into your `config/custom_components` folder and restart.
<!-- ha-marketplace:exclude-end -->

## Set up

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=keba_kecontact_p40)

1. Go to **Settings > Devices & services**. A wallbox that announces itself on your network shows up there as discovered: choose **Add**. Otherwise choose **Add integration** and pick **KEBA P40 Wallbox**.
2. Enter the wallbox's IP address (filled in for a discovered one) and the password of its local `admin` account.

- **IP address:** your router shows it. Give the wallbox a fixed address there. Home Assistant must reach the wallbox on HTTPS port 8443.
- **Password:** it belongs to the wallbox's own `admin` account, not to your KEBA online account.
- **New address or password:** add the wallbox again with the new values. The existing setup is updated and keeps its entities. If the wallbox rejects the stored password, Home Assistant asks for the new one.
- **Certificate:** the wallbox signs its own certificate, so nobody vouches for it. The integration remembers the one the wallbox shows at setup (for a setup made before version 5.3: at the first start after the update) and sends the stored password only to that one. If the wallbox shows another one later, for example after a factory reset, or when you add it again, Home Assistant shows both fingerprints and asks before it trusts the new one. If you did not reset or update the wallbox, check its address first.
- **RFID tag (optional):** open **Configure** on the integration and enter a tag ID. "Start charging" then starts with that tag. The wallbox must know the tag, otherwise starting fails. Empty the field to start without a tag.

## Coming from version 4 of this repository

Up to version 4 this repository held a combined integration for the UDP models and the P40, under the domain `keba`. From version 5 it is the P40 only, under the domain `keba_kecontact_p40`.

If you use it with a P40:

1. Update and restart Home Assistant.
2. Go to **Settings > Devices & services > Add integration** and pick **KEBA P40 Wallbox**. Enter the wallbox's IP address and password. It finds the wallbox in the old integration and asks whether to move it. Submit.
3. If you had set an RFID tag, enter it again under **Configure**.
4. Delete the folder `config/custom_components/keba` if it is still there, and restart.

The move keeps your device and your entities with their IDs, names, areas and history, so dashboards and automations go on working, and it removes the old entry. To start from scratch instead, remove the old entry yourself and then add the wallbox.

What changes for a P40:

- The `keba.*` services are gone. They never reached a P40. Use the charging power limit and the start and stop buttons instead.
- A command the wallbox refuses now raises an error, which stops an automation at that step. Before, it was ignored.
- The charging current limit shows the limit that is set, not the current offered at the moment.
- Session energy keeps the last session's value until the next session starts.
- Session start and end are timestamps.
- A stored RFID tag is now really sent when starting, so a tag the wallbox does not know makes starting fail.
- The sensors "RFID class" and "Cable plugged on charging station" are gone: a P40 has no value for them. "Output" and "Input" are now called "Input X1.1" and "Input X1.2", "X2 Phase Switch" is "Output X2" and "Cable locked" is "Permanent cable lock", which is what the wallbox reports there. Their entity IDs stay.
- Values the wallbox does not report read unknown instead of 0 or off.

A disabled wallbox is not moved. Enable it first, or set it up again.

If you use it with a UDP model, switch to [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba), which this code came from.

## Development

```sh
pip install pytest-homeassistant $(jq -r '.requirements[]' custom_components/keba_kecontact_p40/manifest.json)
pytest
```

The second package is the library, in the version that `manifest.json` requires.

Use a fresh environment, or run `pip uninstall pytest-homeassistant-custom-component` first: the two packages provide the same fixtures and do not work side by side.

## Credits and license

Grew out of [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba) by Philipp Danner. Licensed under [Apache 2.0](LICENSE).
