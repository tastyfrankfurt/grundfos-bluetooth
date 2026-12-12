# Pi Zero bridge: pump to Home Assistant over MQTT

Use this when your Home Assistant machine is too far from the pump for Bluetooth.
A Raspberry Pi Zero W (or any Linux box with Bluetooth) sits near the pump, holds
the Bluetooth connection, and publishes the pump to Home Assistant through your
MQTT broker. The entities appear in Home Assistant on their own (MQTT discovery);
you don't need the Grundfos Bluetooth integration on the Home Assistant side.

What you get in Home Assistant, on a device called after `PUMP_NAME`:

| Entity | What it does |
|---|---|
| Pump enabled (switch) | Off stops the pump (STOP command), on re-enables it (START) |
| Restart pump (button) | STOP, wait 3 s, START. Use it to reset the pump after an overrun |
| Maximum runtime (config switch) | The pump's own overrun protection: stops the pump with an alarm after running longer than the limit |
| Maximum runtime limit (config number) | That limit in minutes (1-240) |
| Alarm, Warning (sensors) | The active alarm or warning by name (e.g. Dry running, Maximum runtime exceeded), or `None` |
| Alarm active (binary sensor) | On while the pump has an alarm |
| Reset alarm (button) | Clears the alarm, like Reset on the pump panel (confirmed on a SCALA1 after a maximum runtime overrun) |
| Motor running (binary sensor) | The motor is running |
| Water demand (binary sensor) | The pump sees water demand (a tap is open) |
| Total starts, Total running time (sensors) | Lifetime counters kept by the pump (read once a minute) |
| Starts today, Running time today (sensors) | Today's figures by the pump's clock; yesterday's are attributes |
| Powered on time (diagnostic) | Hours the pump has had mains power |
| Bluetooth connected (diagnostic) | Whether the bridge currently has the pump connected |
| Bridge last error (diagnostic) | Why the last connection attempt failed, or `none` |
| Status bits (diagnostic, disabled) | Raw status bytes, for debugging |

There is no flow rate sensor: the SCALA1 has no flow meter, and neither the pump nor the
Grundfos GO app reports flow, power or motor speed.

## 1. Prepare the Pi Zero

1. In [Raspberry Pi Imager](https://www.raspberrypi.com/software/) choose your
   Pi model, then **Raspberry Pi OS Lite (32-bit)**. A Pi Zero W v1 can only run
   the 32-bit image. In the settings, set a user name and password, your Wi-Fi,
   and turn on SSH.
2. Put the Pi within a few metres of the pump, power it, and log in with
   `ssh <user>@<hostname>.local`.

## 2. Quick test: can it pair? (2 minutes, nothing to install)

This proves the pump pairs at close range before you install anything.
Close the Grundfos GO app on your phone first, as the pump takes one connection
at a time.

```
sudo bluetoothctl
power on
agent NoInputNoOutput
default-agent
pairable on
scan on
```

Wait until `FC:A8:9B:04:B0:75` shows up (with your pump's address), then:

```
scan off
```

Press **Connect** on the pump so its blue LED flashes, and straight away:

```
connect FC:A8:9B:04:B0:75
```

Within a few seconds you should see `Paired: yes` (or `[CHG] ... Bonded: yes`).
Check with `info FC:A8:9B:04:B0:75`, which also shows the signal strength (RSSI;
better than -80 is comfortable). If it paired:

```
trust FC:A8:9B:04:B0:75
disconnect FC:A8:9B:04:B0:75
quit
```

If `connect` succeeds but it never says `Paired: yes`, type
`pair FC:A8:9B:04:B0:75` while the LED is still flashing.

## 3. Install the bridge

```
curl -sSL https://raw.githubusercontent.com/tastyfrankfurt/grundfos-bluetooth/master/bridge/install.sh | sudo sh
```

It installs the Debian packages it needs (`python3-bleak`, `python3-paho-mqtt`),
so nothing has to compile on the Pi Zero, copies this repository to
`/opt/grundfos-bluetooth`, and adds a systemd service.

Then set your MQTT details:

```
sudo nano /etc/grundfos-bridge.env
```

For the Mosquitto add-on, `MQTT_HOST` is your Home Assistant Pi's IP address (or
`homeassistant.local`), and any Home Assistant user name and password works as the
MQTT login. Making a dedicated user such as `grundfos` under
Settings → People → Users is tidiest.

## 4. Pair (once) and start

If the quick test in step 2 paired, the bond is already stored, and this just
checks it works. Otherwise press **Connect** on the pump when asked.

```
sudo /opt/grundfos-bluetooth/bridge/pair.sh
sudo systemctl enable --now grundfos-bridge
```

`pair.sh` prints the pump's model, serial number and current status when it
works. To pair again from scratch, use `sudo /opt/grundfos-bluetooth/bridge/pair.sh --forget`.

The pump should now appear in Home Assistant under
Settings → Devices & services → MQTT.

## Logs and updates

```
journalctl -u grundfos-bridge -f          # live log
sudo systemctl restart grundfos-bridge    # after editing the config
```

Set `DEBUG=1` in `/etc/grundfos-bridge.env` to log every Bluetooth frame.
To update, run the install command from step 3 again; it keeps your config.

## How it works

The bridge follows what the Grundfos GO app does: connect, wait for the pump
to start encryption (it bonds only while the Connect LED flashes; afterwards it
reuses the stored key), enable notifications on the Grundfos service, send the
GENIBus connect request, then poll every few seconds. Polling doubles as the
keep-alive. If the link drops it reconnects on its own, backing off up to two
minutes. The GENIBus code is shared with the Home Assistant integration
(`custom_components/grundfos_bluetooth/genibus.py`); see `PROTOCOL.md`.
