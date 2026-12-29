# KEBA Charging Station for Home Assistant

A custom integration for KEBA wallboxes. It talks to the **KeContact P40 and P40 Pro** over their local REST API, and to the older UDP models (P30 and similar) through [`keba-kecontact`](https://pypi.org/project/keba-kecontact/). Nothing goes through the KEBA cloud.

It uses the domain `keba`, so it replaces Home Assistant's built-in KEBA integration while it is installed.

This is a community project and is not affiliated with KEBA.

## What you get

- Sensors for status, charging power, session and total energy, currents, voltages, offered current and temperature
- Binary sensors for plugged in, charging, authentication and the active session
- A number to set the charging current
- A lock to authorize and deauthorize charging
- Buttons to enable, disable, refresh and (P40) restart the wallbox
- The services `keba.start`, `keba.stop`, `keba.set_current`, `keba.set_failsafe` and, on the UDP models, the rest of the built-in integration's services

On a P40 the integration polls with a backoff and reuses its login. Polling the wallbox too hard is what makes its REST API answer HTTP 500 after a few days.

## Install

1. Open the Marketplace (HACS on older Home Assistant versions) and choose **Custom repositories**.
2. Add `https://github.com/lpostiglione/homeassistant-keba` as an **Integration**.
3. Download **KEBA Charging Station (P40 / P30)** and restart Home Assistant.

To install by hand, copy `custom_components/keba` into your `config/custom_components` folder and restart.

## Set up

1. Go to **Settings > Devices & services > Add integration** and pick **Keba Charging Station**.
2. Enter the wallbox's IP address. Leave it empty to search the network for UDP models.
3. For a P40, also enter the password of the wallbox's local `admin` account.

The integration detects by itself whether the host is a P40 or a UDP model.

## Development

```sh
pip install pytest-homeassistant-custom-component aioresponses keba-kecontact==4.3.1
pytest
```

## Credits and license

Based on [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba) by Philipp Danner, the beta version of the built-in integration. Licensed under [Apache 2.0](LICENSE).
