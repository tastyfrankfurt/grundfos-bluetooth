# Pump energy and power card

A dashboard card showing the pump's power over the last 24 hours, today's (and
yesterday's) energy use, and a date picker to step back through earlier days.

## What the pump can and can't report

The SCALA1 has no power meter and no temperature sensor, and the Grundfos GO app
never reads either from it (see [PROTOCOL.md](../../PROTOCOL.md)). It does keep an
exact lifetime running-time counter, and it draws a fairly steady power while the
motor runs, so:

- **Power** is estimated: the running power you set while *Motor running* is on, 0 W otherwise.
- **Energy** is estimated from the pump's own running-time counter x running power,
  as a `total_increasing` kWh sensor, so Home Assistant keeps long-term statistics
  for it and you can add it to the Energy dashboard as an individual device.
- **Temperature** is not available from the pump. The card has a commented line
  where you can add a temperature sensor of your own.

The running power defaults to 750 W, the rated input power of the SCALA1 3-45.
The pump usually draws less than its rating, so for an accurate figure measure it
once with a smart plug or power meter while it runs, and set that in the
*Garden pump running power* helper. A change only affects energy counted afterwards.

## Setup

1. Copy [grundfos_pump_energy.yaml](grundfos_pump_energy.yaml) to `/config/packages/`
   and make sure `configuration.yaml` loads packages:

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

2. Check the entity IDs at the top of the file. They're written for the MQTT bridge
   with `PUMP_NAME=Garden pump`. With the Bluetooth integration they're usually
   `sensor.total_running_time` and `binary_sensor.motor_running`.
3. Restart Home Assistant (Developer tools > YAML > Check configuration first).
4. Add a card: Edit dashboard > Add card > Manual, and paste
   [grundfos_pump_card.yaml](grundfos_pump_card.yaml). Fix the entity IDs there too
   if yours differ.

The energy sensor starts at 0 and counts from the first time the running-time
counter moves after setup. Charts fill in as statistics build up (hourly statistics
appear after the first full hour).

## Using the card

- The top row shows energy used today and yesterday, and today's running time.
- *Last 24 hours* is the exact power and motor on/off history. Click a graph to open
  the full History view, where you can pick any date range.
- The date picker drives the two charts below it: use the arrows to go back a day
  (or switch to week/month/year) and see energy used and average/peak power for
  that period.
