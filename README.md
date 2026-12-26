# Home Assistant integration for Rivian (Unofficial)

[![GitHub Release][releases-shield]][releases]
![GitHub all releases][download-all]
![GitHub release (latest by SemVer)][download-latest]
[![GitHub Activity][commits-shield]][commits]

An unofficial Rivian integration for Home Assistant, installed through the Marketplace (HACS, built into Home Assistant since 2026.11).

To use this extension, you'll need the following information

- Rivian Username
- Rivian Password
- Rivian Account's MFA/OTP Device (optional, depending on your Rivian account settings)

Your vehicle must be in delivered status and possession for this integration to function.

# Disclaimer

This [Home Assistant](https://www.home-assistant.io/) integration is not affiliated, associated, nor sponsored by Rivian Automotive, Inc.

Any use of this integration is at the sole discretion and risk of the Rivian vehicle owner integrating it into their Home Assistant installation. This owner takes full responsibility for protecting their local Home Assistant installation.

This integration is provided out of love and passion towards the Rivian ownership community. It focuses on building insights and awareness into the state of one's vehicle for use by the owner and the owner alone.

This integration will not share user or vehicle data outside Home Assistant, a single-user environment hosted and running within an owner's private network and hardware systems. The one exception is optional: with the **Outside temperature sensor** option on, the vehicle's location, rounded to about 1 km, is sent to [Open-Meteo](https://open-meteo.com/) for the outside temperature.

![Home Assistant Rivian Card](.github/images/home_assistant_rivian_entity_card.jpg)

<!-- ha-marketplace:exclude-start -->

## Installation

1. Use the Marketplace. In **Settings** > **Marketplace**, choose **Add from link**, enter `https://github.com/bretterer/home-assistant-rivian` and add it (adding a repository asks you to connect GitHub first). If the Marketplace can't tell what type it is, choose **Integration** and add it again. Then open **Rivian (Unofficial)** and install it. Now skip to 7.
   - To try a beta, choose **Install another version** from the repository's menu and pick it. To get betas as updates, choose **Include pre-releases** from the same menu.
2. Without the Marketplace, use the tool of choice to open the directory (folder) for your Home Assistant configuration (where you find `configuration.yaml`).
3. If you do not have a `custom_components` directory (folder) there, you need to create it.
4. In the `custom_components` directory (folder) create a new folder called `rivian`.
5. Download _all_ the files from the `custom_components/rivian/` directory (folder) in this repository.
6. Place the files you downloaded in the new directory (folder) you created.
7. Restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Setup

[![Add Integration][add-integration-badge]][add-integration] or in the Home Assistant UI go to **Settings** > **Devices & services**, select **Add integration** and search for "Rivian (Unofficial)".

## Configuration

To connect your newly installed integration to pull available sensor data (see the below example) for your Rivian vehicle, you should follow the following configuration recommendations. Not doing so could put your main Rivian account at risk of being locked and available.

- One Time Password (**recommended**) - It is best security practice always to enable One Time Password / Multi-Factor Authentication. This way, your credentials (username + password) can not be used without your explicit consent through the personal device configured on your Rivian account.
- No Account Reuse* (**recommended**) - Another best security practice is not to reuse accounts or credentials across different integrations (e.g., sharing credentials between Home Assistant and your everyday account). We highly recommend the owner *invite a new driver\*, for example, `user+<purpose>@domain.com`, and use only this profile for configuration within Home Assistant. **Note:** Sensors will not be displayed for this new driver until the driver is signed in to a Rivian phone app and linked to the vehicle like an actual new driver. You may temporarily sign out of your Rivian phone app to set up this driver profile: Profile icon (bottom nav bar) > "Manage account" > Sign out (top right corner).

The configuration flow is as follows:

1. **Username and Password (required)**
   - For the integration to work, we require a username and password to a Rivian account with an active _driver profile_ for the vehicle you wish to monitor remotely.
2. **OTP/MFA (optional)**
   - If OTP is enabled on the account provided, you will receive a text from Rivian with a one-time use passcode entered at this step.

\*Developers and Maintainers of this project take no personal responsibility for misconfiguration or misuse of the code provided by this integration. Account security is entirely the sole responsibility of the owner configuring this integration. Accounts may become locked/quarantined due to this unofficial integration.

## Remote Vehicle Control

In addition to viewing vehicle data, it is also possible to issue certain vehicle commands remotely via Home Assistant as you would in the Rivian mobile app.

**Note:** Pairing Gen 2 R1T and R1S vehicles (2025 model year and later) and the R2 is in beta. Owners have confirmed it works on both. They pair only through an [ESP32 Bluetooth proxy](https://esphome.io/projects/?type=bluetooth), not a Bluetooth adapter on the Home Assistant machine: Linux's Bluetooth system can't see their pairing service.

To enable this feature, you need to have:

- Home Assistant instance with a Bluetooth adapter (or [ESP32 Bluetooth proxy](https://esphome.io/projects/?type=bluetooth)) with a minimum Bluetooth version of 4.2
  - The Bluetooth adapter/proxy needs to be within reach of your vehicle's Bluetooth radio to complete the one-time, in-vehicle pairing process
  - After pairing, Bluetooth is no longer required as commands are sent remotely via the Rivian cloud
- Two-factor authentication (2FA) enabled on your Rivian account
- An available slot for a phone key (currently limited to 4 per vehicle as of vehicle software 2023.26.00)

To set up vehicle control, open the integration's **Configure** menu, choose **Set up a phone key** and pick the vehicle. Home Assistant adds a phone key to it, named after your Home Assistant location (typically "Home"), then walks you through pairing:

1. In your vehicle, open **Settings** (⚙️) and go to **Drivers and keys**
2. Select **Set up** next to Home Assistant's phone key
3. Select **Submit** in Home Assistant, which then finds the vehicle and pairs with it
   - To stop, close the dialog. If Set up timed out in the vehicle, select **Set up** again and choose **Try again**.
   - On Darwin (macOS) based systems, a pop-up will appear which you will have to manually click to allow pairing. On Linux or Windows systems, this happens automatically.

Set up one vehicle at a time. If you choose **Pair later**, or the key is set up but not paired, a repair under **Settings > System > Repairs** lets you pair it from there. To remove Home Assistant's phone key from a vehicle, choose **Remove a phone key** in the **Configure** menu.

Note: If you are having issues with pairing your vehicle, we recommend investing in an ESP32 with Bluetooth proxy installed as it offers flexibility in placement and has been proven to work where other adapters have not.

Re-pairing a vehicle through the same ESPHome Bluetooth proxy: the proxy keeps the pairing from the earlier time, which the vehicle may no longer accept once the old key is removed from it. Home Assistant tries to clear that old pairing first, which needs the proxy to connect to the vehicle. In some setups the old pairing may stop it from connecting. If pairing keeps failing after the vehicle was paired through the proxy before, a factory reset of the proxy may help (some have a **Factory reset** button on their device page). A factory reset also clears the proxy's other Bluetooth pairings and saved settings: devices paired through it may need pairing again, and on a Wi-Fi proxy, you may need to set up Wi-Fi again.

## Available Sensors

Entities are available for all models (R1T, R1S and R2) unless noted otherwise.

| Name                                                  | Domain         | Description                                                                                                                    |
| ----------------------------------------------------- | -------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| 12V battery health                                    | Sensor         |                                                                                                                                |
| Active driver                                         | Sensor         | The name of the active driver.                                                                                                 |
| Altitude                                              | Sensor         | Its `accuracy` attribute is the estimated error, when known                                                                    |
| Amperage                                              | Sensor         | Wallbox current                                                                                                                |
| Amperage maximum                                      | Sensor         | Wallbox maximum current                                                                                                        |
| Battery capacity                                      | Sensor         |                                                                                                                                |
| Battery cell type\*                                   | Sensor         |                                                                                                                                |
| Battery LFP calibration\*                             | Binary sensor  | Whether the LFP battery needs a calibration charge                                                                             |
| Battery power output status\*                         | Sensor         | Whether the battery's power output is nominal or affected by the cold                                                          |
| Battery state of charge                               | Sensor         |                                                                                                                                |
| Battery state of charge limit                         | Sensor         |                                                                                                                                |
| Battery state of charge available\*                   | Sensor         | Charge available now; lower than the charge level while the battery is cold                                                    |
| Battery state of charge unavailable (cold)\*          | Sensor         | Charge unavailable until the cold battery warms up                                                                             |
| Battery temperature\*                                 | Sensor         | The average of the battery's cells, as last reported; not updated while the vehicle sleeps                                     |
| Battery temperature maximum\*                         | Sensor         |                                                                                                                                |
| Battery temperature minimum\*                         | Sensor         |                                                                                                                                |
| Battery thermal runaway propagation                   | Sensor         |                                                                                                                                |
| Battery thermal status                                | Sensor         |                                                                                                                                |
| Bearing                                               | Sensor         | Its `accuracy` attribute is the estimated error, when known                                                                    |
| Bluetooth module failure status door front left\*     | Sensor         |                                                                                                                                |
| Bluetooth module failure status door front right\*    | Sensor         |                                                                                                                                |
| Bluetooth module failure status fascia front\*        | Sensor         |                                                                                                                                |
| Bluetooth module failure status fascia rear\*         | Sensor         |                                                                                                                                |
| Bluetooth module failure status instrument controls\* | Sensor         |                                                                                                                                |
| Bluetooth module failure status overhead console\*    | Sensor         |                                                                                                                                |
| Brake fluid level                                     | Sensor         |                                                                                                                                |
| Cabin auto ventilation\*                              | Binary sensor  | On/off status                                                                                                                  |
| Cabin climate preconditioning                         | Binary sensor  | Running/not running status                                                                                                     |
| Cabin climate preconditioning type                    | Sensor         |                                                                                                                                |
| Cabin temperature                                     | Sensor         |                                                                                                                                |
| Car wash mode                                         | Binary sensor  | On/off status                                                                                                                  |
| Cellular carrier\*                                    | Sensor         |                                                                                                                                |
| Cellular mode\*                                       | Sensor         |                                                                                                                                |
| Cellular signal bars\*                                | Sensor         |                                                                                                                                |
| Cellular signal strength\*                            | Sensor         |                                                                                                                                |
| Charge port                                           | Binary sensor  | Open/closed status, R1T and R1S only                                                                                           |
| Charge port door next action                          | Sensor         | R1T and R1S only                                                                                                               |
| Charger connection                                    | Binary sensor  | Plugged in/unplugged status                                                                                                    |
| Charger derate status                                 | Sensor         |                                                                                                                                |
| Charger state                                         | Sensor         | Detailed charging state: charging, scheduled, complete, waiting on charger, errors, etc.                                       |
| Charging cost                                         | Sensor         | Cost of the current or last charging session                                                                                   |
| Charging energy delivered                             | Sensor         | Energy delivered in the current or last charging session                                                                       |
| Charging fault                                        | Sensor         | Why charging is disabled or reduced, if it is                                                                                  |
| Charging range added                                  | Sensor         | Range added in the current or last charging session                                                                            |
| Charging rate                                         | Sensor         | Range added per hour while charging                                                                                            |
| Charging schedule days                                | Sensor         |                                                                                                                                |
| Charging speed                                        | Sensor         | Charging power                                                                                                                 |
| Charging start time                                   | Sensor         | Start of the current or last charging session                                                                                  |
| Charging status                                       | Binary sensor  | Charging/not charging status                                                                                                   |
| Charging status                                       | Sensor         | Wallbox status: available, plugged in, charging, etc.                                                                          |
| Charging time elapsed                                 | Sensor         | Time spent actively charging in the current or last session                                                                    |
| Charging time remaining                               | Sensor         |                                                                                                                                |
| Charging time remaining validity\*                    | Sensor         | Whether the charging time remaining is valid, or the battery is discharging                                                    |
| Closure state                                         | Binary sensor  | Open/closed status of all closures                                                                                             |
| Cold range impact\*                                   | Sensor         | Range lost to cold weather                                                                                                     |
| Cold range notification                               | Sensor         | Whether cold weather is reducing range                                                                                         |
| Defrost/defog                                         | Binary sensor  | Running/not running status                                                                                                     |
| Departure schedule _name_                             | Switch         | One per schedule, to enable or disable it, R1T and R1S only (see [Departure Schedules](#departure-schedules))                  |
| Destination                                           | Sensor         | Final stop of the active navigation trip                                                                                       |
| Destination ETA                                       | Sensor         | Estimated arrival at the destination                                                                                           |
| Door front left                                       | Binary sensor  | Open/closed status                                                                                                             |
| Door front left lock                                  | Binary sensor  | Locked/unlocked status                                                                                                         |
| Door front right                                      | Binary sensor  | Open/closed status                                                                                                             |
| Door front right lock                                 | Binary sensor  | Locked/unlocked status                                                                                                         |
| Door rear left                                        | Binary sensor  | Open/closed status                                                                                                             |
| Door rear left lock                                   | Binary sensor  | Locked/unlocked status                                                                                                         |
| Door rear right                                       | Binary sensor  | Open/closed status                                                                                                             |
| Door rear right lock                                  | Binary sensor  | Locked/unlocked status                                                                                                         |
| Door state                                            | Binary sensor  | Open/closed status of all doors                                                                                                |
| Drive mode                                            | Sensor         |                                                                                                                                |
| Driver temperature                                    | Sensor         |                                                                                                                                |
| Drivers                                               | Sensor         | Number of drivers with access to the vehicle                                                                                   |
| Estimated vehicle range                               | Sensor         |                                                                                                                                |
| Front trunk                                           | Binary sensor  | Open/closed status                                                                                                             |
| Front trunk lock                                      | Binary sensor  | Locked/unlocked status                                                                                                         |
| Front trunk next action                               | Sensor         |                                                                                                                                |
| Gear Guard                                            | Binary sensor  | Locked/unlocked status, R1T and R1S only                                                                                       |
| Gear Guard alarm                                      | Binary sensor  | Tampered/clear status                                                                                                          |
| Gear Guard streaming consent\*                        | Sensor         | Whether Gear Guard live streaming is consented to in the vehicle, or not set                                                   |
| Gear Guard streaming daily limit\*                    | Sensor         | Whether the daily Gear Guard live streaming limit is reached                                                                   |
| Gear Guard streaming limit reset\*                    | Sensor         | When the daily Gear Guard live streaming limit resets, while it's reached                                                      |
| Gear Guard video mode                                 | Sensor         |                                                                                                                                |
| Gear Guard video status                               | Sensor         |                                                                                                                                |
| Gear Guard video terms accepted\*                     | Sensor         |                                                                                                                                |
| Gear selector                                         | Sensor         |                                                                                                                                |
| Gear tunnel left                                      | Binary sensor  | Open/closed status, R1T only                                                                                                   |
| Gear tunnel left lock                                 | Binary sensor  | Locked/unlocked status, R1T only                                                                                               |
| Gear tunnel left next action                          | Sensor         | R1T only                                                                                                                       |
| Gear tunnel right                                     | Binary sensor  | Open/closed status, R1T only                                                                                                   |
| Gear tunnel right lock                                | Binary sensor  | Locked/unlocked status, R1T only                                                                                               |
| Gear tunnel right next action                         | Sensor         | R1T only                                                                                                                       |
| Heated seat 3rd row left                              | Binary sensor  | Running/not running status, R1S only                                                                                           |
| Heated seat 3rd row right                             | Binary sensor  | Running/not running status, R1S only                                                                                           |
| Heated seat front left                                | Binary sensor  | Running/not running status                                                                                                     |
| Heated seat front right                               | Binary sensor  | Running/not running status                                                                                                     |
| Heated seat rear left                                 | Binary sensor  | Running/not running status                                                                                                     |
| Heated seat rear right                                | Binary sensor  | Running/not running status                                                                                                     |
| Heated steering wheel                                 | Binary sensor  | Running/not running status                                                                                                     |
| In use state                                          | Binary sensor  | Moving/stopped status                                                                                                          |
| Keys                                                  | Sensor         | Number of phone keys across all drivers                                                                                        |
| Liftgate                                              | Binary sensor  | Open/close status, R1S and R2 only                                                                                             |
| Liftgate lock                                         | Binary sensor  | Locked/unlocked status, R1S and R2 only                                                                                        |
| Liftgate next action                                  | Sensor         | R1S and R2 only                                                                                                                |
| Limited acceleration (cold)                           | Sensor         |                                                                                                                                |
| Limited regenerative braking (cold)                   | Sensor         |                                                                                                                                |
| Locked state                                          | Binary sensor  | Locked/unlocked status of all closures                                                                                         |
| Next stop                                             | Sensor         | Next stop of the active navigation trip, including charging stops, past the one the vehicle is at (its `arrived_at` attribute) |
| Next stop distance                                    | Sensor         | Distance left to the next stop                                                                                                 |
| Next stop drive time                                  | Sensor         | Driving time left to the next stop                                                                                             |
| Next stop ETA                                         | Sensor         | Estimated arrival at the next stop                                                                                             |
| No updates since                                      | Sensor         | When the vehicle last reported data; empty unless that was over 10 minutes ago                                                 |
| Odometer                                              | Sensor         |                                                                                                                                |
| Outside temperature                                   | Sensor         | Open-Meteo's current temperature at the vehicle's location; only with the _Outside temperature sensor_ option on (see below)   |
| Parked energy last 24 hours                           | Sensor         | Energy used while parked in the last 24 hours                                                                                  |
| Parked energy last 8 hours\*                          | Sensor         | Energy used while parked in the last 8 hours                                                                                   |
| Parked energy latest session                          | Sensor         | Energy used while parked in the current or last park session                                                                   |
| Pet comfort                                           | Binary sensor  | Running/not running status                                                                                                     |
| Pet comfort temperature status                        | Sensor         |                                                                                                                                |
| Power                                                 | Sensor         | Wallbox power                                                                                                                  |
| Power maximum                                         | Sensor         | Wallbox maximum power                                                                                                          |
| Power state                                           | Sensor         |                                                                                                                                |
| Range threshold                                       | Sensor         |                                                                                                                                |
| Rear hitch status                                     | Sensor         | Nothing, an accessory or a trailer on the hitch                                                                                |
| Remote charging available                             | Sensor         |                                                                                                                                |
| Saved location                                        | Sensor         | Home or work, as saved in the Rivian app, or elsewhere                                                                         |
| Service mode                                          | Sensor         |                                                                                                                                |
| Software                                              | Update         |                                                                                                                                |
| Software OTA - Download progress                      | Sensor         |                                                                                                                                |
| Software OTA - Install duration                       | Sensor         |                                                                                                                                |
| Software OTA - Install ready                          | Sensor         |                                                                                                                                |
| Software OTA - Install time                           | Sensor         |                                                                                                                                |
| Software OTA - Install type                           | Sensor         | R1T and R1S only                                                                                                               |
| Software OTA - Last install result                    | Sensor         |                                                                                                                                |
| Software OTA - Status                                 | Sensor         |                                                                                                                                |
| Speed                                                 | Sensor         | Its `accuracy` attribute is the estimated error, when known                                                                    |
| Tailgate                                              | Binary sensor  | Open/close status, R1T only                                                                                                    |
| Tailgate lock                                         | Binary sensor  | Locked/unlocked status, R1T and R1S only                                                                                       |
| Tailgate next action                                  | Sensor         | R1T only                                                                                                                       |
| Tire pressure front left                              | Sensor         |                                                                                                                                |
| Tire pressure front left status                       | Sensor         | OK/warning status                                                                                                              |
| Tire pressure front left validity                     | Binary sensor  | OK/problem status                                                                                                              |
| Tire pressure front right                             | Sensor         |                                                                                                                                |
| Tire pressure front right status                      | Sensor         | OK/warning status                                                                                                              |
| Tire pressure front right validity                    | Binary sensor  | OK/problem status                                                                                                              |
| Tire pressure rear left                               | Sensor         |                                                                                                                                |
| Tire pressure rear left status                        | Sensor         | OK/warning status                                                                                                              |
| Tire pressure rear left validity                      | Binary sensor  | OK/problem status                                                                                                              |
| Tire pressure rear right                              | Sensor         |                                                                                                                                |
| Tire pressure rear right status                       | Sensor         | OK/warning status                                                                                                              |
| Tire pressure rear right validity                     | Binary sensor  | OK/problem status                                                                                                              |
| Tonneau                                               | Binary sensor  | Open/close status, R1T with a powered tonneau only                                                                             |
| Tonneau lock                                          | Binary sensor  | Locked/unlocked status, R1T with a powered tonneau only                                                                        |
| Trailer status                                        | Sensor         |                                                                                                                                |
| _Vehicle name_                                        | Device tracker | Vehicle location, named after the vehicle itself, with the GPS accuracy when known                                             |
| Vehicle updates                                       | Binary sensor  | OK/problem status: a problem when nothing has arrived from Rivian for 10 minutes                                               |
| Vented seat front left                                | Binary sensor  | Running/not running status                                                                                                     |
| Vented seat front right                               | Binary sensor  | Running/not running status                                                                                                     |
| Voltage                                               | Sensor         | Wallbox voltage                                                                                                                |
| Voltage maximum                                       | Sensor         | Wallbox maximum voltage                                                                                                        |
| Wi-Fi connection status\*                             | Sensor         |                                                                                                                                |
| Wi-Fi frequency\*                                     | Sensor         |                                                                                                                                |
| Wi-Fi link speed\*                                    | Sensor         |                                                                                                                                |
| Wi-Fi network\*                                       | Sensor         | Network name (SSID)                                                                                                            |
| Wi-Fi security\*                                      | Sensor         |                                                                                                                                |
| Wi-Fi signal bars\*                                   | Sensor         |                                                                                                                                |
| Wi-Fi signal strength\*                               | Sensor         |                                                                                                                                |
| Window calibration front left state                   | Sensor         |                                                                                                                                |
| Window calibration front right state                  | Sensor         |                                                                                                                                |
| Window calibration liftgate state                     | Sensor         | R2 only                                                                                                                        |
| Window calibration rear left state                    | Sensor         |                                                                                                                                |
| Window calibration rear right state                   | Sensor         |                                                                                                                                |
| Window front left                                     | Binary sensor  | Open/close status                                                                                                              |
| Window front right                                    | Binary sensor  | Open/close status                                                                                                              |
| Window liftgate                                       | Binary sensor  | Open/closed status, R2 only                                                                                                    |
| Window rear left                                      | Binary sensor  | Open/close status                                                                                                              |
| Window rear right                                     | Binary sensor  | Open/close status                                                                                                              |
| Windows next action                                   | Sensor         |                                                                                                                                |
| Wiper fluid level                                     | Binary sensor  | OK/problem status                                                                                                              |

\* Disabled by default

### Remote Vehicle Controls

Unless noted, these controls need a phone key paired over Bluetooth (see [Remote Vehicle Control](#remote-vehicle-control)), which is in beta for Gen2 R1T and R1S vehicles and the R2. They're available for all models unless noted, and some also depend on the features your vehicle reports.

| Name                       | Domain  | Description                                                                                                                                              |
| -------------------------- | ------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Alarm                      | Switch  | Sound/mute alarm                                                                                                                                         |
| Cabin climate              | Climate | Adjust cabin temperature/preset                                                                                                                          |
| Charge limit               | Number  | Set battery charge limit percent                                                                                                                         |
| Charge port door           | Cover   | Open/close the powered charge port door, R1T and R1S only                                                                                                |
| Charging enabled           | Switch  | Enable/disable charging while vehicle plugged in and below battery state of charge limit                                                                 |
| Charging schedule amperage | Number  | Set charging schedule amperage limit                                                                                                                     |
| Charging schedule enabled  | Switch  | Enable/disable charging schedule                                                                                                                         |
| Charging schedule end      | Time    | Set charging schedule end time                                                                                                                           |
| Charging schedule start    | Time    | Set charging schedule start time                                                                                                                         |
| Climate hold               | Switch  | Start/end a climate hold, vehicles with climate hold only                                                                                                |
| Climate hold duration      | Number  | Set how long a climate hold lasts, 2 to 8 hours; doesn't need a phone key                                                                                |
| Closures                   | Lock    | Lock/unlock all closures                                                                                                                                 |
| Drop tailgate              | Button  | Drop tailgate, R1T only                                                                                                                                  |
| Front trunk                | Cover   | Open/close front trunk                                                                                                                                   |
| Gear Guard cameras         | Camera  | Live view of each Gear Guard camera, vehicles with Connect+ Gear Guard live cam only; one viewer at a time, about an hour a day                          |
| Gear Guard video           | Switch  | Enable/disable gear guard video                                                                                                                          |
| Liftgate                   | Cover   | Open/close liftgate, R1S and R2 only                                                                                                                     |
| Open gear tunnel left      | Button  | Open left gear tunnel, R1T only                                                                                                                          |
| Open gear tunnel right     | Button  | Open right gear tunnel, R1T only                                                                                                                         |
| Pet comfort                | Switch  | Turn pet comfort on/off, vehicles with pet comfort only                                                                                                  |
| Seat 3rd row left heat     | Select  | Set 3rd row left seat heat level, R1S only                                                                                                               |
| Seat 3rd row right heat    | Select  | Set 3rd row right seat heat level, R1S only                                                                                                              |
| Seat front left heat       | Select  | Set front left seat heat level                                                                                                                           |
| Seat front left vent       | Select  | Set front left seat vent level                                                                                                                           |
| Seat front right heat      | Select  | Set front right seat heat level                                                                                                                          |
| Seat front right vent      | Select  | Set front right seat vent level                                                                                                                          |
| Seat rear left heat        | Select  | Set rear left seat heat level                                                                                                                            |
| Seat rear right heat       | Select  | Set rear right seat heat level                                                                                                                           |
| Software                   | Update  | Trigger OTA update, if available                                                                                                                         |
| Steering wheel heat        | Switch  | Turn on/off steering wheel heat                                                                                                                          |
| Tonneau                    | Cover   | Open/close tonneau, R1T with a powered tonneau only                                                                                                      |
| Wake                       | Button  | Wake vehicle                                                                                                                                             |
| Windows                    | Cover   | Vent/close all windows, vehicles that report remote window control only (not the R2)                                                                     |

### Departure Schedules

Departure schedules precondition the cabin ahead of a departure time. They do not need vehicle control to be enabled or a paired phone. They're for the R1T and R1S only; the R2 doesn't have departure schedules.

Rivian sends no schedule list at all for a vehicle that has none, so if none arrives within 30 seconds of connecting, Home Assistant assumes the vehicle has no schedules. Until then the schedule actions and the **Precondition cabin** button wait for the list.

Each schedule gets its own Departure schedule _name_ switch to enable or disable it. Its attributes show the schedule's settings, including the `schedule_id` the update and delete actions take. The remaining settings, including the departure time and days, are changed with the update action (Home Assistant has no multi-day selector entity, and a per-schedule time entity crowds the controls card). Schedules are created, changed and removed with actions:

| Action                             | Description                                                          |
| ---------------------------------- | -------------------------------------------------------------------- |
| `rivian.create_departure_schedule` | Create a schedule                                                    |
| `rivian.update_departure_schedule` | Change a schedule, fields that are left out keep their current value |
| `rivian.delete_departure_schedule` | Delete a schedule, which also stops preconditioning it has started   |

```yaml
action: rivian.create_departure_schedule
data:
  device_id: <your vehicle>
  name: Weekdays
  departure_time: "07:30:00"
  days: [Monday, Tuesday, Wednesday, Thursday, Friday]
  temperature: 21 # in your HA unit system; use e.g. 70 if that is °F
  front_defrost: Defrost
  front_left_seat: Heat2
  steering_wheel: Heat1
```

The departure time is local to the vehicle. The temperature is entered in your Home Assistant unit system — 16–29 °C, or about 61–84 °F — and converted to °C for Rivian. Seats take `Off`, `Heat1`, `Heat2` or `Heat3`, the front seats also take `Vent1`, `Vent2` or `Vent3`, and the steering wheel takes `Off` or `Heat1`. Front defrost takes `Off`, `Defrost` or `Defog`. Schedule names are limited to 24 characters.

### Precondition Cabin (keyless)

On vehicles without a paired phone, the **Precondition cabin** button starts cabin preconditioning now by creating a short-lived departure schedule, which the vehicle preconditions for right away. It is created only for those vehicles, since paired vehicles already have the full Cabin Climate entity, and only for the R1T and R1S, since it needs departure schedules.

The button departs in 20 minutes, at the driver's set temperature (within the 16–29 °C schedule limits). The vehicle may not precondition for a departure about 15 minutes or less away, which is why it's 20. For a different lead time or temperature, use the `rivian.precondition_cabin` action, which works for any R1T or R1S, paired or not:

```yaml
action: rivian.precondition_cabin
data:
  device_id: <your vehicle>
  lead_time: 30 # minutes, 20–60; optional, defaults to 20
  temperature: 72 # in your HA unit system; optional, defaults to the driver's set temperature
```

The temporary schedule is a departure schedule named `HA Precondition Now`, with its own Departure schedule switch showing its departure time and temperature. Pressing the button or running the action again before it departs changes that schedule rather than adding another. Home Assistant deletes it once it has departed, so it doesn't repeat weekly, and when the integration is removed. If it can't, such as when Rivian can't be reached, the log says to delete it in the Rivian app.

Preconditioning runs until the departure time. To stop it early, turn off the schedule's switch or delete the schedule.

The departure time is computed in Home Assistant's timezone and interpreted by Rivian in the vehicle's local timezone, which the API does not expose. This assumes the two match (the vehicle is near home); if they differ, the button may precondition at the wrong time. Home Assistant recognizes its temporary schedules by their name, which the departure schedule actions don't let you use. Since one always departs within the hour, any schedule named `HA Precondition Now` that doesn't, including one you move further out in the Rivian app, is treated as departed and deleted. Don't give your own schedules that name in the app.

### Navigation

These actions need only the signed-in account, not a paired phone key.

| Action                 | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rivian.search_places` | Search for places like the Rivian app (`query`, from the vehicle's location or a `location`); returns `results` (`place_id`, `name`, `address`, `location`, `drive_distance` in m, `drive_duration` in s), or type-ahead `predictions` with `autocomplete`                                                                                                                                                                                                                                                                                          |
| `rivian.send_location` | Send a `location` (`latitude`, `longitude`, by default Home Assistant's home; optionally a search result's `place_id`, `name` and `address`, so the vehicle shows its name) to a vehicle's navigation, which starts navigating there, or adds it as a stop if it's already navigating. Or send a `destination` instead: text Rivian looks up, like `REI Denver` or a street address                                                                                                                                                                 |
| `rivian.plan_trip`     | Plan a trip to `stops` with Rivian's trip planner without sending it (from the vehicle's location or a `location`, leaving with the battery level or a `starting_charge`, optional `arrival_range`); returns `status` (`OK`, `NO_ROUTE_FOUND` or `FAILED_TO_ARRIVE_ABOVE_TARGET`), the distance in m, drive, charging and total time in s, `arrival_charge` in % and `waypoints`. Like `rivian.send_trip`, it assumes an adapter is on hand, uses every charging network and avoids nothing. A `rivian.search_places` result can be a stop as it is |
| `rivian.send_trip`     | Send `stops` (each a `name`, by default "Stop 1" and so on, and a `location`, by default Home Assistant's home) to a vehicle's navigation, which plans the route and charging stops, ending any active trip first (optional `arrival_range`). A `rivian.search_places` result can be a stop as it is                                                                                                                                                                                                                                                |
| `rivian.end_trip`      | End the trip a vehicle is navigating                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |

### Outside temperature

The vehicle doesn't report an outside temperature, so with the **Outside temperature sensor (from Open-Meteo)** option on (**Settings** > **Devices & services** > Rivian (Unofficial) > **Configure**; off by default) each vehicle gets an _Outside temperature_ sensor with the current temperature at its location from the public [Open-Meteo](https://open-meteo.com/) API. Only the location, rounded to about 1 km, is sent. It's looked up when the location is first known, every 15 minutes after that (a failed lookup is retried after 1, 2 and 5 minutes), and when the vehicle has moved more than about a kilometer, at most once every 5 minutes. The sensor is unavailable until the first lookup and when the lookups have failed for an hour. With the option off nothing is sent and the sensor isn't created.

## Trip Route Card

The integration includes a dashboard card that shows a vehicle on a map. While it's navigating, the card shows the trip's route and the vehicle, with the stops along the way numbered in trip order and a flag on the destination. The next stop is larger, charging stops are in a different color, and hovering over or tapping a stop, or selecting it with the keyboard, shows its name and arrival time. Clicking a stop, tapping it again or pressing Enter on it opens the Next stop sensor for the next stop, and the Destination sensor for the others. Otherwise, it follows the vehicle's location.

The card is loaded automatically. Add it from the card picker ("Rivian trip") and pick the vehicle's Destination sensor in the visual editor, or use YAML:

```yaml
type: custom:rivian-trip-card
entity: sensor.<vehicle>_destination # the vehicle's Destination sensor
title: Trip # optional
vehicle: device_tracker.<vehicle>_location # optional, a different location to show
search: true # optional, a place search
```

The vehicle's location and next stop are found automatically from the Destination sensor's vehicle. Set `vehicle` to show a different location instead.

With `search` on, a search box over the map finds places as you type, nearest drive first, with their address and driving distance and time. A chosen place shows at the bottom of the map with **Go**, which sends it to the vehicle's navigation, or **Add stop** during a trip, which adds it as the next stop. A sleeping vehicle can take up to a minute to pick up a place: the card shows the trip as it will be meanwhile, and sends the place once more if the trip hasn't changed after that. During a trip, the bottom shows the time left, the destination, its arrival time and charge, the number of stops, **Stops** and **End**. It uses the [navigation actions](#navigation).

**Stops** lists the trip's stops in order, with the charging stops the vehicle planned and what each charges (for example "Charge 20% → 80% · 30 min"). Tapping a stop's name zooms the map to it, and the button under the zoom buttons shows the whole route again. Drag a stop by its handle (or use the arrow keys on it) to reorder, or remove it, then **Update route** sends the stops as a new trip, and the vehicle plans its charging stops again. The Destination sensor's `stops` attribute has each stop's `arrival_state_of_charge`, and for charging stops `departure_state_of_charge` and `charge_duration` (s).

## Special Thanks

- [jrgutier](https://github.com/jrgutier) - Helped with getting information on the Rivian API
- [tmack8001](https://github.com/tmack8001) - Helping with Development and Testing
- [natekspencer](https://github.com/natekspencer) - Keeping the integration up-to-date with changes from Home Assistant

---

[commits-shield]: https://img.shields.io/github/commit-activity/w/bretterer/home-assistant-rivian?style=flat-square
[commits]: https://github.com/bretterer/home-assistant-rivian/commits/main
[releases-shield]: https://img.shields.io/github/release/bretterer/home-assistant-rivian.svg?style=flat-square
[releases]: https://github.com/bretterer/home-assistant-rivian/releases
[download-all]: https://img.shields.io/github/downloads/bretterer/home-assistant-rivian/total?style=flat-square
[download-latest]: https://img.shields.io/github/downloads/bretterer/home-assistant-rivian/latest/total?style=flat-square
[add-integration]: https://my.home-assistant.io/redirect/config_flow_start?domain=rivian
[add-integration-badge]: https://my.home-assistant.io/badges/config_flow_start.svg
[rivian-discord]: https://discord.gg/jEc5RUPd

## Trademark Legal Notices

All product names, trademarks and registered trademarks in the images in this
repository, are property of their respective owners. All images in this
repository are used by the Home Assistant project for identification purposes
only.

The use of these names, trademarks and brands appearing in these image files,
do not imply endorsement.
