"""Constants for the KEBA KeContact P40 integration."""

DOMAIN = "keba_kecontact_p40"

MIN_CURRENT = 6  # A, the technical minimum
MAX_CURRENT = 32  # A, the highest P40 rating
# The domain versions 1 to 4 of this repository used, for the UDP models and the P40 together.
# Only those versions made `keba` entries with device_type "p40"; the entries of Home
# Assistant's own Keba integration and of dannerph/homeassistant-keba are never touched.
OLD_DOMAIN = "keba"

CONF_RFID = "rfid"
# SHA-256 of the certificate the wallbox showed when it was set up, as hex. Every later
# connection must show the same one: the wallbox signs its own, so no authority vouches for it.
CONF_FINGERPRINT = "fingerprint"
# In the entry's data until its first setup: the ID of the old entry the user chose to move here
CONF_TAKE_OVER = "take_over"

# Entities of earlier versions that never showed a value of their own: (platform, key)
REMOVED_ENTITIES = (("sensor", "RFID class"), ("binary_sensor", "Plug_charging_station"))


def bare(serial: str | None) -> str:
    """A stored serial number without quotes: a wallbox that answers with a JSON string had
    them kept around it by earlier versions."""
    return (serial or "").strip('"')
