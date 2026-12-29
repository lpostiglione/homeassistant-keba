# KEBA KeContact P40 for Home Assistant

A custom integration for the **KEBA KeContact P40 and P40 Pro** wallboxes. It talks to the wallbox's local REST API. Nothing goes through the KEBA cloud.

For the P30, P20 and other models that use the UDP interface, use Home Assistant's built-in Keba integration or [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba).

This is a community project and is not affiliated with KEBA.

## What you get

- Sensors for status, charging power, session and total energy, currents and voltages per phase, offered current, temperature and the current session
- Binary sensors for plugged in, charging and session active
- A number for the maximum charging current. It sets the installation's "maximum available current", the same setting the KEBA app changes
- A lock to authorize and deauthorize charging. It reads unlocked while a charging session is open, also when the car has stopped drawing power
- Buttons to refresh, to restart the wallbox and, on socket models, to unlock the socket

The integration polls every 15 seconds, backs off when the wallbox does not answer, and reuses its login. Polling a P40 harder than that is what makes its REST API answer HTTP 500 after a few days.

## Install

Needs Home Assistant 2026.10 or newer.

1. Open the Marketplace (HACS on older Home Assistant versions) and choose **Custom repositories**.
2. Add `https://github.com/lpostiglione/homeassistant-keba` as an **Integration**.
3. Download **KEBA KeContact P40** and restart Home Assistant.

To install by hand, copy `custom_components/keba_kecontact_p40` into your `config/custom_components` folder and restart.

## Set up

1. Go to **Settings > Devices & services > Add integration** and pick **KEBA KeContact P40**.
2. Enter the wallbox's IP address and the password of its local `admin` account.

## Coming from version 4 of this repository

Up to version 4 this repository held a combined integration for the UDP models and the P40, under the domain `keba`. From version 5 it is the P40 only, under the domain `keba_kecontact_p40`.

If you use it with a P40:

1. Update and restart Home Assistant.
2. Go to **Settings > Devices & services > Add integration** and pick **KEBA KeContact P40**. It finds the wallbox you already set up and offers to move it. Submit.
3. Delete the folder `config/custom_components/keba` if it is still there, and restart.

The move keeps your device and your entities with their IDs, names, areas and history, so dashboards and automations go on working. One thing changes: the `keba.*` services are gone. They never reached a P40. Use the charging current number and the lock instead.

A disabled wallbox is not moved. Enable it first, or set it up again.

If you use it with a UDP model, switch to [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba), which this code came from.

## Development

```sh
pip install pytest-homeassistant-custom-component
# pip takes the newest habluetooth, which the test harness of this Home Assistant cannot patch
pip install habluetooth -c "$(python -c 'import homeassistant, pathlib; print(pathlib.Path(homeassistant.__file__).parent / "package_constraints.txt")')"
pytest
```

## Credits and license

Grew out of [dannerph/homeassistant-keba](https://github.com/dannerph/homeassistant-keba) by Philipp Danner. Licensed under [Apache 2.0](LICENSE).
