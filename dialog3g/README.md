# Dialog 3G Meter

Reads the Master Meter Dialog 3G with rtl_433 25.12 and publishes the gallon total.

Protocol 260 does not emit bits for this wide FSK. rtl_433 is tuned to 916.302 MHz with `-Y minmax` and a Manchester flex decoder (`FSK_MC_ZEROBIT`, 8.4 us). A frame is kept only when the Dialog 3G checksum matches. Each count is 10 gallons. Serial 09304243 is `sensor.water_meter`. Serial 09189897 is `sensor.water_meter_09189897`.

Stop the rtl_433 add-on before starting this one. Both want the same dongle.

`GET /latest` on port 8434 returns the newest checksum-valid reading for each serial. With the Mosquitto add-on installed, readings are also published to `dialog3g/<serial>/state`.

A saved frequency near 916.0 MHz is tuned to 916.302 MHz so both tones sit inside the 1 Msps passband. Gain starts at auto. If rtl_433 reports RSSI above 0 dB, gain moves to 49.6, then 40.2. `-S known` writes `.cu8` clips to `/share/dialog3g/`, and only the newest 20 are kept. The log reader accepts non-UTF-8 bytes from rtl_433.
