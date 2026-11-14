# Vehicle control

In addition to viewing data, you can send some commands from Home Assistant, as in the Rivian phone app (lock/unlock, climate, charging limits, seat heat, closures and more; see the controls table in [Entities](entities.md)).

**Pairing Gen 2 R1T and R1S vehicles (2025 model year and later) and the R2 is in beta.** Owners have confirmed it works on both. They pair only through an [ESP32 Bluetooth proxy](https://esphome.io/projects/?type=bluetooth), not a Bluetooth adapter on the Home Assistant machine: Linux's Bluetooth system can't see their pairing service. Data and analytics work normally either way.

## Requirements

- A Home Assistant host with a Bluetooth adapter (version 4.2 or newer), or an [ESP32 Bluetooth proxy](https://esphome.io/projects/?type=bluetooth). It must be within reach of the vehicle during the one-time pairing. Afterwards commands travel through the Rivian cloud and Bluetooth is no longer needed.
- Two-factor authentication enabled on your Rivian account.
- A free phone-key slot on the vehicle (the limit is 4).

## Pairing

Open the integration's **Configure** menu, choose **Set up a phone key** and pick the vehicle. Home Assistant adds a phone key to it, named after your Home Assistant location (typically "Home"), then walks you through pairing:

1. In the vehicle, open **Settings** (⚙️) and go to **Drivers and keys**.
2. Select **Set up** next to Home Assistant's phone key.
3. Select **Submit** in Home Assistant, which then finds the vehicle and pairs with it. To stop, close the dialog. If Set up timed out in the vehicle, select **Set up** again and choose **Try again**. On macOS a pop-up asks you to allow pairing; on Linux and Windows it happens automatically.

Set up one vehicle at a time. If you choose **Pair later**, or the key is set up but not paired, a repair under **Settings > System > Repairs** lets you pair it from there. To remove Home Assistant's phone key from a vehicle, choose **Remove a phone key** in the **Configure** menu; the vehicle's controls are removed with it.

If pairing is unreliable, an ESP32 Bluetooth proxy usually fixes it. When re-pairing a vehicle through the same ESPHome Bluetooth proxy, the proxy keeps the pairing from the earlier time, which the vehicle may no longer accept once the old key is removed from it. Home Assistant tries to clear that old pairing first, which needs the proxy to connect to the vehicle, and in some setups the old pairing stops it from connecting. If pairing keeps failing after the vehicle was paired through the proxy before, a factory reset of the proxy may help (some have a **Factory reset** button on their device page). A factory reset also clears the proxy's other Bluetooth pairings and saved settings: devices paired through it may need pairing again, and on a Wi-Fi proxy, you may need to set up Wi-Fi again.

Commands only run while the vehicle is in Park, and respect the optional zone restriction (**Configure** > **Settings**). A sleeping vehicle is woken first.
