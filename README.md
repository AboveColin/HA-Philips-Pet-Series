# Philips Pet Series for Home Assistant

Bring your **Philips Pet Series** smart feeder into
[Home Assistant](https://www.home-assistant.io/). Feed the cat from a dashboard
button, use the meal schedule in your automations, watch the live camera, and
get told when the food is running low.

Signing in takes an email address and a code. That is the whole setup. The
feeder, its sensors and the camera video are all configured for you.

## What you can do with it

**Feeding.** A feed-now button, portion size, the portion used for scheduled
meals, and the full meal schedule as a Home Assistant calendar. You can read the
next meal from an automation, or dispense a portion when you are out and running
late.

**The camera.** Live video and audio, plus the most recent motion snapshot as
the still image. It works straight away. There is no camera URL to hunt down and
nothing to copy across from another app.

**Camera settings.** Privacy mode, night vision, motion detection, image flip,
on-screen display, anti-flicker, siren and volume, all as entities. The card
surfaces the four you reach for; the rest live on the device page.

**App settings.** The switches the Philips app keeps for each feeder: the
camera on or off, video recording on motion, and the app's push notifications.
A feeder in the HomeID app has a notification switch for each feeder event,
such as meal dispensed, low food and the desiccant bag reminder. A feeder in
the Pet Series app has the motion notification only.

**Meal voice.** If you recorded a voice in the Philips app, the **Meal voice**
select chooses which recording the feeder plays at a meal, and the **Play meal
voice** button plays it on the feeder. Record, rename and remove voices in the
app; Home Assistant shows the list the app keeps.

**Knowing what is going on.** Online and offline status, food level, feeding
faults, the filter-replacement reminder, and firmware versions. On a feeder the
filter-replacement reminder is the app's "Replace desiccant bag" reminder.
Recent events such as motion, meals and faults arrive as sensors you can
trigger automations from.

**On the local network.** The **On local network** and **LAN address**
entities listen for the broadcast the feeder sends on UDP port 6667 every few
seconds. Broadcasts do not reach a Home Assistant container on a bridged
Docker or Podman network, so these entities stay unavailable there. Run the
container with host networking to use them.

## Supported devices

Philips Pet Series feeders in the PAW range, including the PAW5320 smart feeder
with camera. A feeder without a camera works too, and gives you the feeding and
sensor side.

If you have a Pet Series device that is not picked up, please
[open an issue](https://github.com/AboveColin/HA-Philips-Pet-Series/issues) and
say which model you have. Adding one is usually a small change.

## Before you start

You need Home Assistant with [HACS](https://hacs.xyz/) installed, and your
feeder already set up in the Philips Pet Series app or the Philips HomeID app,
on a Philips or home.id account. If it is not paired yet, do that in the app
first. The integration finds feeders from both apps with one login.

## Installing

The integration is in the default HACS store, so there is no custom repository
to add.

1. Open **HACS** in Home Assistant.
2. Search for **Philips Pet Series**.
3. Select it, choose **Download**, then restart Home Assistant.

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=AboveColin&repository=HA-Philips-Pet-Series&category=integration)

If you would rather do it by hand, copy `custom_components/philips_pet_series`
into your Home Assistant `config/custom_components/` directory and restart.

## Signing in

1. Go to **Settings**, then **Devices & Services**, then **Add Integration**,
   and search for **Philips Pet Series**.
2. Enter the email address of your Philips or home.id account.
3. Philips emails you a one-time code. Type it in.

Every home and supported device on the account is added automatically. Your
login is kept fresh in the background, so you should not need to do this again.
If it ever does expire, Home Assistant shows a **Reconfigure** prompt that asks
for a new code.

### Moving a feeder to the HomeID app

Philips does not move a feeder for you. The HomeID app pairs the feeder
again, and Philips removes its meals. Update this integration before you move
the feeder, so that Home Assistant saves the meal schedule first. If the
HomeID app says that the feeder is paired to another account, remove the
feeder in the Pet Series app and try again.

When you move a feeder from the Philips Pet Series app to the Philips HomeID
app, or pair it again, Philips gives it a new device id. Home Assistant finds
the feeder under the new id without a new login. The old device stays behind
with unavailable entities, and **Settings**, then **Repairs** shows an issue
for it. Open the issue and choose:

- **Move to** the new feeder: the old entities go to the new device, so their
  entity ids, history and dashboard cards stay. If Home Assistant saw the meal
  schedule of the old feeder, the repair can also create those meals on the
  new feeder, because the app removes them in the move.
- **Remove the old device only**: the old device and its entities are removed.

The camera address for Frigate and other recorders contains the device id. After
**Move to**, the old address leads to the new feeder, so the recorder keeps
working. See the [NVR guide](docs/nvr.md).

## A note about the camera

The feeder only allows a couple of camera connections at once, and holding one
open permanently can push the Philips app off. So by default the integration
connects only while something is actually watching, and lets go afterwards.

That suits normal dashboard use. If you want a recorder pulling the stream
around the clock, switch **Camera streaming** to **Always on** in the
integration options, and expect the phone app to lose live view while it runs.

The feeder sends its video as HEVC (H.265), and not every browser can play
that. Firefox, for example, shows only the still image. If the live picture does
not start, try a Chromium-based browser such as Chrome, or convert the stream to
H.264 as described in
[docs/nvr.md](docs/nvr.md#option-b-recording-plus-live-view-in-a-web-browser).

### Talking through the feeder

The feeder has a speaker, and the camera entity can send your voice to it.
Home Assistant added two-way audio for cameras in 2026.11 as a preview feature,
so three things have to be in place:

- Home Assistant 2026.11 or later. This was tested on 2026.12.
- **Two-way audio** switched on under **Settings > System > Labs**.
- Home Assistant opened over HTTPS, because a browser only gives a page the
  microphone on a secure address.

Then open the camera entity and press **Start talking** below the live picture.
Press **Stop talking** when you are done. The picture and the sound from the
feeder keep playing while you talk.

On an older Home Assistant the camera works as before, without the button.

Recording in Frigate, go2rtc or a similar NVR is covered in
**[docs/nvr.md](docs/nvr.md)**, including which settings to change first and
what each option costs you in CPU.

## Changing the meal schedule from an automation

Three actions change the schedule that is stored on the feeder:

| Action | What it does |
| --- | --- |
| `philips_pet_series.create_meal` | Adds a meal: time, portions (1 to 20), and optionally a name, the weekdays and whether it is on |
| `philips_pet_series.update_meal` | Changes the meal at a time. What you leave out stays as it is |
| `philips_pet_series.delete_meal` | Removes the meal at a time |

A meal is named by its time, because a feeder cannot have two meals at the same
time. For example, breakfast later and smaller while you are on holiday:

```yaml
triggers:
  - trigger: state
    entity_id: input_boolean.holiday
    to: "on"
actions:
  - action: philips_pet_series.update_meal
    data:
      device_id: 1234567890abcdef1234567890abcdef
      time: "07:00"
      new_time: "09:00"
      portions: 2
```

Pick the action and the feeder in the visual editor, and Home Assistant fills in
the device id. When Philips refuses a change, the action fails with the reason.
These actions change every following day. To change one meal once, use the
switches and buttons below.

## Skipping a meal

The schedule stays on the feeder and keeps running without Home Assistant. You
can make single exceptions:

| Entity | What it does |
| --- | --- |
| **Skip meal 19:04** (a switch per meal) | Skips this meal once |
| **Feed next meal now** | Serves the portions of the next meal now, and skips it at its time |
| **Skip next meal** | Skips the next meal, because you fed by hand |
| **One portion given** | Takes one portion off the next meal, because you gave it already. Each press takes one more, until the meal is skipped. Dispenses nothing |
| **Switch all meals on** | Ends all skips, puts lowered portions back, and also switches on the meals you switched off in the app |
| **Meal still off** (a problem sensor) | Goes on when a skipped meal could not be switched on again, or lowered portions could not be put back |

To skip a meal, Home Assistant switches it off in the Philips cloud and switches
it on again five minutes after its time. Until then the Philips app shows it as
off. The skip switch goes off by itself. Lowered portions work the same way: the
app shows the lower count, and the usual count comes back after the meal.

- A meal that starts in less than a minute cannot be skipped any more.
- After **Feed next meal now** or **Skip next meal**, both buttons refuse a second
  press for a minute. It would take the meal after next.
- When the feeder does not confirm the feed command, the next meal stays
  scheduled and Home Assistant asks you to check the bowl.
- When you switch a skipped meal on in the Philips app, the skip ends. When you
  change lowered portions in the app, your number stays.
- When a change fails, the next meal goes back to its full amount.

**A changed meal needs Home Assistant and the internet to go back to normal.**
While either is down the meal stays off or small, on the following days too.
Home Assistant makes up for it as soon as both work again. Before you replace
this version with one that has no skip switches, press **Switch all meals on**.

### Take dispensed portions off the meal plan

Switch on **Meal plan: deduct dispensed food** when treats should not come on top
of the meals. What you dispense with **Feed one portion**, **Dispense portions
now** or the feeder card is then taken off the next meal, once. When you dispense
as much as the next meal has, or more, that meal is skipped. Do not press **One
portion given** as well, or the food counts twice.

Two switches on the page of the feeder control this. They are also in the options
of the integration, under **Configure**. With several feeders, they apply to all
of them.

| Switch | Default | What it does |
| --- | --- | --- |
| **Meal plan: deduct dispensed food** | Off | On: portions you dispense come off the next meal. Off: dispensing never changes the meal plan |
| **Meal plan: deduct beyond next meal** | Off | On: portions that the next meal does not have come off the meals after it, also those of the next day. Off: they are extra food, and **One portion given** refuses once the next meal is skipped |

- Food dispensed in the Philips app or with the button on the feeder is not
  counted.
- When the feed command fails, or the feeder is offline, nothing is taken off.
- When the food is out but the meal could not be changed, for example less than a
  minute before it, the feed button reports no error. A notification tells you
  instead, and the meal is served in full.

### A notification when a meal stays off

Replace the two entity ids with yours.

```yaml
alias: Feeder meal still off
triggers:
  - trigger: state
    entity_id: binary_sensor.feeder_meal_still_off
    to: "on"
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: Pet feeder
      message: >-
        Switched off or too small:
        {{ state_attr('binary_sensor.feeder_meal_still_off', 'meals') | join(', ') }}.
        Correct it in the Philips app.
```

### A card for the skips

```yaml
type: entities
title: Pet feeder
entities:
  - sensor.feeder_next_meal
  - switch.feeder_skip_meal_19_04
  - switch.feeder_skip_meal_22_04
  - button.feeder_feed_next_meal_now
  - button.feeder_skip_next_meal
  - button.feeder_one_portion_given
  - button.feeder_switch_all_meals_on
  - binary_sensor.feeder_meal_still_off
```

## The dashboard cards

The integration ships three Lovelace cards and registers them for you, so there
is no second HACS download and no resource to add by hand. After installing,
search the card picker for **Philips**.

| Card | For |
| --- | --- |
| **Philips Pet Series feeder** | The next meal and feeding by hand |
| **Philips Pet Series camera** | The picture, and the privacy and motion switches |
| **Philips Pet Series health** | Connection, firmware and anything needing attention |

They share one look, one set of sizes and one set of colour settings, so a
dashboard built from all three reads as one thing.

<img src="docs/screenshots/feeder-card.png" alt="The feeder card: a countdown ring to the next meal, the day's remaining feeding times, a portion stepper and a dispense button" width="380">

### The feeder card

A ring counts down to the next scheduled meal, filling as the wait goes on, with
the time and what will be served next to it. Below that are the rest of the
day's feeding times, a portion stepper with the weight worked out from the
feeder's own portion size, a dispense button, any active food or filter problem,
and when the feeder last dispensed. An unreachable feeder fades its header, so
you can see it across the room.

The card looks its entities up through the integration rather than by name, so
renaming an entity does not break your dashboard.

#### Settings

Everything is in the visual editor, grouped into **Feeding**, **Sections** and
**Appearance**, with a live preview beside it. The same options in YAML:

```yaml
type: custom:philips-feeder-card
device_id: 2487611038fe2be6d9b0e1afe71a6014 # pick this in the card editor
name: Kitchen feeder
```

| Option | Default | What it does |
| --- | --- | --- |
| `device_id` | *required* | Which feeder the card is for |
| `name` | the device name | Title in the header |
| `confirm` | `false` | Require a second tap before dispensing |
| `default_portions` | `1` | How many portions the stepper starts on |
| `max_portions` | the feeder's own limit | Lowers the stepper's ceiling. It can only ever lower it, so a dashboard cannot ask the feeder for more than it accepts |
| `show_next_meal` | `true` | The next-meal section |
| `show_ring` | `true` | The countdown ring. With it off, the time to go is shown beside the clock instead |
| `show_schedule` | `true` | The rest of the day's feeding times |
| `show_feed` | `true` | The stepper and dispense button |
| `show_problems` | `true` | Food and filter warnings |
| `show_last_dispensed` | `true` | The footer |
| `layout` | `full` | How much room the card takes. See below |
| `animations` | `true` | Motion. See below |

### Sizes

Every card comes in several sizes, so it fits a wide desktop column or a single
cell of a sections grid. Denser sizes drop decoration, never numbers. Each card
offers only the sizes it actually implements: `tile` is the feeder card's, since
it is the only one whose job fits on one line.

| `layout` | Roughly | What it is |
| --- | --- | --- |
| `full` | 6 rows | Everything, roomy. The model line and the paw watermark are on |
| `compact` | 5 rows | Same content, tighter, no watermark or model line |
| `slim` | 3 rows | Smaller ring and clock, and the stepper sits on the same row as the dispense button |
| `tile` | 1 row | One line: name, countdown, a warning icon if something is wrong, and a round dispense button. Tapping the rest opens more info |

The card reports these sizes to Home Assistant, so it takes sensible space in a
sections view without you resizing it by hand, and you can still stretch or
shrink it from the card's own resize handle.

At `tile` size a stepper would be unusable, so its button dispenses whatever
`default_portions` is set to. `confirm` still applies.

Mix the size with the section toggles for the shape you want. A slim card with
nothing but the next meal and the controls:

```yaml
type: custom:philips-feeder-card
device_id: 2487611038fe2be6d9b0e1afe71a6014
layout: slim
show_schedule: false
show_last_dispensed: false
```

A row of feeders for a wall tablet, glance only:

```yaml
type: custom:philips-feeder-card
device_id: 2487611038fe2be6d9b0e1afe71a6014
layout: tile
show_feed: false
```

### Motion

The card moves a little, and only where the movement says something:

- The card fades up as it arrives, and the feeding times arrive left to right
  in the order you read them.
- The countdown ring draws itself once on the first paint, then eases between
  values rather than jumping.
- The portion count springs when you change it, so a tap registers even if you
  are not looking straight at the number.
- The dispense button sweeps while the command is in flight, then confirms with
  a tick and a hop of the paw. An offline status dot pulses. A button waiting
  for your confirming tap breathes.

Nothing loops for the sake of it: a healthy feeder sitting idle is completely
still.

Turn it off with the **Animations** switch in any of the cards' editors, or
`animations: false`.
If your device or browser is set to reduce motion, the card honours that and
stays still whatever this option says.

### The camera card

The feeder's live picture, with round toggles for the switches the camera has:
privacy mode, motion detection, the pre-feeding snapshot and the on-screen
display. With privacy mode on, the frame says so rather than leaving you to
interpret a black rectangle.

```yaml
type: custom:philips-camera-card
device_id: 2487611038fe2be6d9b0e1afe71a6014
camera_view: live # or: auto
```

| Option | Default | What it does |
| --- | --- | --- |
| `camera_view` | `live` | `live` streams while you are looking at the card, and shows a **LIVE** badge. The integration lets the connection go when nothing is watching, but the feeder only allows a couple at once, so a live view can push the phone app off meanwhile. `auto` shows the periodically refreshed still instead and leaves the feeder alone |
| `show_picture` | `true` | The picture |
| `show_controls` | `true` | The row of camera switches |
| `show_last_motion` | `true` | The footer. With it off, the last motion moves onto the picture instead |

Sizes: `full`, `compact`, `slim`. Slim also narrows the picture to 21:9.

### The health card

Everything about the feeder that is not feeding. First whether anything needs
attention, then the readouts worth having, then any maintenance button the
feeder offers.

The warning strip is always honest in both directions. When nothing is wrong it
says so, rather than showing an empty space you have to interpret as good news.
Tiles only appear for what your feeder actually reports, so a feeder with no
filter has no filter row.

```yaml
type: custom:philips-health-card
device_id: 2487611038fe2be6d9b0e1afe71a6014
```

| Option | Default | What it does |
| --- | --- | --- |
| `show_problems` | `true` | The warning strip |
| `show_stats` | `true` | Cloud, firmware, portion size and feeding fault |
| `show_actions` | `true` | Maintenance buttons, currently **Reset filter** |

Sizes: `full`, `compact`, `slim`.

### Making it yours

The cards have their own look rather than borrowing Home Assistant's, so you can
tell which cards on a dashboard are the feeder's. The settings below apply to
all three.

The header and accent gradients have colour pickers in the **Appearance**
section of the editor. If you would rather set them once for every card, they
are CSS variables you can put in your own theme:

| Variable | Default | What it colours |
| --- | --- | --- |
| `--pps-hero-start` / `--pps-hero-end` | `#0e3b47` / `#1f7a6f` | The header gradient |
| `--pps-accent-start` / `--pps-accent-end` | `#ff9d2f` / `#ff5f6d` | The dispense button and the countdown ring |
| `--pps-accent` | `#ff8347` | The confirmation outline |
| `--pps-online-color` / `--pps-offline-color` | `#4ade80` / `#f87171` | The status dot |
| `--pps-card-radius` | `18px` | Corner rounding |

Everything else follows your theme's own text, divider and error colours, so the
cards read correctly in light and dark without any configuration.

If your Lovelace runs in YAML mode, Home Assistant owns the resource list, so
add the resource yourself. The exact line to add is written to the log at
startup.

## Documentation

Full guides covering installation, day to day use, every entity, automation
examples and troubleshooting live in the
**[wiki](https://github.com/AboveColin/HA-Philips-Pet-Series/wiki)**.

## Getting help

Something not working, or a device not recognised? Open an
[issue](https://github.com/AboveColin/HA-Philips-Pet-Series/issues). For
questions, ideas and showing off what you have automated, there is
[Discussions](https://github.com/AboveColin/HA-Philips-Pet-Series/discussions).

This is an independent community project. It is not made, backed or supported by
Philips or Versuni.

## Contributing

Pull requests are welcome. If you are planning something substantial, open an
issue first so we can talk it through.

## Supporting the project

This integration is free and stays free. If it is useful to you, you can support its
development through [GitHub Sponsors](https://github.com/sponsors/AboveColin).
Sponsorship is voluntary and unlocks nothing: every feature, fix and security
update ships in the public release.

## License

MIT.
