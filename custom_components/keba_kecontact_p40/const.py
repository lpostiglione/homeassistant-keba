"""Constants for the KEBA KeContact P40 integration."""

DOMAIN = "keba_kecontact_p40"
# The domain versions 1 to 4 of this repository used, for the UDP models and the P40 together.
# Only those versions made `keba` entries with device_type "p40"; the entries of Home
# Assistant's own Keba integration and of dannerph/homeassistant-keba are never touched.
OLD_DOMAIN = "keba"

CONF_RFID = "rfid"
# In the entry's data until its first setup: the ID of the old entry the user chose to move here
CONF_TAKE_OVER = "take_over"
