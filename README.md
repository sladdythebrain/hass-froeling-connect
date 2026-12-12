[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)

# Home Assistant - Froeling Connect integration

This is a custom component to allow you to manage and controll your Fröling devices in Home Assistant using the unofficial API.  
This component is currently in beta. It works for me, but it may be unstable. It might take some time for me to get around to implementing fixes as I am rather busy right now.

### Features

* Automatically discovers your facilities and components
* Monitor and set parameters 
* Groups entities into devices
* Compatible with all Fröling components (in theory)
* Uses persistent token and only reauthenticates when necessary
* Configuration via UI, adjustable polling interval
* Completely async
* Notifications (warnings/faults from Fröling Connect) as entities and events, see below

### Issues

I am aware of these issues/missing features and I am planning to fix/implement them soon.  

* This is an unofficial implementation of the api. Updates from Fröling may break this component.
* I can't test this component for every possible Fröling setup. There may be errors I have not anticipated.
* Maybe there is an api ratelimit I am not aware of. Waits 0.5s between api calls.
* Not all parameters are implemented. Known missing:
   - Dates
   - Ignition
   - "Heating circuit operating mode can be edited"  
  
  Skipped parameters are logged in debug mode. Open an issue to report any further missing parameters.

### TODO:

Most of these do not impact the functionality of the integration.

- [ ] Centralize the platform-distribution (what platform for what parameter)
- [ ] Give every entity device class (manual map)
- [ ] Handle internet unavailable
- [ ] Disable less popular entities by default
- [ ] Use `available` property
- [ ] Optimize api calls: don't fetch disabled components
- [ ] Implement Code Tests (started: notification tests in `tests/`)
- [ ] Clean entity and device registry when parameters disappear/change
- [ ] Comment/Type and clean code

### Notifications

Notifications shown in the Fröling Connect app (e.g. "ash box full") are polled every 5 minutes.
Each facility device gets these entities:

| Entity | Description |
|---|---|
| `sensor.<facility>_last_notification` | Short description of the newest notification (e.g. "Check fuel outfeeder"), falling back to its full text (body) or subject. Attributes: `notification_id`, `code`, `severity`, `timestamp`, `unread`, `subject`, `message` (full text), `solutions` (possible causes and solutions from Fröling: list of `reason`, `solution`), `recent_notifications` (the 5 newest notifications without connection losses, newest first: `id`, `timestamp`, `severity`, `code`, `subject`, `description`, `solutions`, `unread`) |
| `sensor.<facility>_last_warning_fault` | Short description of the newest warning, error or alarm (fallback as above), so later info notifications do not hide it. Attributes as the last notification sensor, without `recent_notifications` |
| `sensor.<facility>_unread_notifications` | Number of unread notifications (diagnostic) |
| `binary_sensor.<facility>_unread_warning_fault` | On while the newest warning, error or alarm is unread |
| `sensor.<facility>_last_connection_loss` | Time of the latest "boiler lost connection to the Connect server" notification (diagnostic) |
| `event.<facility>_notification` | Fires once per new notification. Event types: `info`, `warning`, `error`, `alarm`, `unknown`. Event data as the sensor attributes |

Notes:
* The API has no "active/resolved" state for notifications, only read/unread. Only the newest warning/error/alarm
  counts for the binary sensor (older unread ones are ignored). It turns off once that notification is marked as read
  in the Fröling Connect app, not when the cause is fixed.
  Likewise, the last warning/fault sensor keeps showing the newest problem until a newer one arrives.
* `severity` and the event type are the API's `notificationType`, lower-cased.
* "Lost connection to the Connect server" notifications (errors without error id) happen almost nightly and are
  never followed by a "reconnected" notification. They fire no event, are not shown as last notification and do
  not affect the binary sensor; see the
  `last_connection_loss` sensor instead.
* The notification text (body) needs one extra request per notification. It is fetched once for the 5 newest
  notifications, the newest warning/fault and new ones (at most 5 per poll), then cached. If that request fails, the subject is used and the body is fetched on the
  next poll, so the sensor state can change from subject to description. Use the event entity to trigger automations.
* `message`, `solutions` and `recent_notifications` are not stored in the recorder (state history). The `description` is the
  text after "Beschreibung:" in the body; while a body is not fetched yet, the text of the same error code is used.
* Notifications that already exist when Home Assistant starts do not fire events. Notifications created while
  Home Assistant was not running are not reported as events.

Example automation:

```yaml
triggers:
  - trigger: state
    entity_id: event.my_facility_notification
conditions:
  - condition: template
    value_template: "{{ trigger.to_state.attributes.event_type in ['warning', 'error', 'alarm'] }}"
actions:
  - action: notify.notify
    data:
      message: "Fröling: {{ trigger.to_state.attributes.message }}"
```

### Notification history (statistics)

The complete notification history kept by Fröling Connect (usually several years) is imported into Home Assistant
as long-term statistics with the real notification timestamps. Per facility (`<facility_id>` is the Fröling
facility id) these external statistics exist:

| Statistic id | Counts |
|---|---|
| `froeling_connect:<facility_id>_notifications_code_<code>` | Notifications with error id `<code>`, e.g. `code_173` = ash box full, `code_179` = ash box removed too long (happens when emptying it) |
| `froeling_connect:<facility_id>_notifications_connection_losses` | "Boiler lost connection to the Connect server" notifications (errors without error id) |
| `froeling_connect:<facility_id>_notifications_other` | Other notifications without error id (e.g. info) |

Each statistic has hourly values: `state` is the number of notifications in that hour, `sum` the total count so far.
The name contains the code's description once the text of one such notification is known.

Notes:
* Every notification ever seen is stored in Home Assistant (`.storage/froeling_connect.<entry_id>.notification_history`),
  so the statistics survive restarts and never shrink, even if Fröling Connect later deletes old notifications.
* Requires the `recorder` (enabled by default) and Home Assistant 2025.4 or newer (older versions skip the
  statistics, everything else works). Removing the integration deletes the stored history, but not the
  statistics; delete them in Developer tools → Statistics if wanted.

Show them with a *Statistics graph* card, e.g. ash box emptyings per month:

```yaml
type: statistics-graph
chart_type: bar
period: month
stat_types:
  - change
entities:
  - froeling_connect:12345_notifications_code_179
```

In automations or scripts, read them with the `recorder.get_statistics` action:

```yaml
action: recorder.get_statistics
data:
  statistic_ids:
    - froeling_connect:12345_notifications_code_173
  start_time: "2025-01-01 00:00:00"
  period: day
  types:
    - change
response_variable: ash_box_full
```

### Ash box fill level (fork feature)

For every facility that reports its operating hours (`operationHours` parameter), the integration estimates how
full the ash box is. Entities on the facility device:

| Entity | Meaning |
|---|---|
| Button *Ash box emptied* | Press after emptying the ash box: fill level restarts at 0 % |
| Sensor *Ash box fill level* | Operating hours since the last emptying in % of the operating hours per filling (max. 100 %; attribute `overdue` once more hours were used) |
| Sensor *Ash box full (forecast)* | When the box will be full, from the average operating hours per day of the last 7 days (attribute `operating_hours_per_day`) |
| Sensor *Ash box last emptied* | Time of the last emptying |
| Sensor *Boiler stops at the latest* | After "ash box full" (173) the boiler heats for at most 20 hours (Fröling's cause text). Time of the first 173 since the last emptying plus 20 h, unknown otherwise (attributes `full_reported_at`, `limit_hours`). Counted in wall-clock time: on a real installation the boiler stopped 20 h after the warning, with only about 12 operating hours in between |
| Number *Operating hours per ash box filling* | Operating hours one filling lasts (default 220 h, learned, can be set manually) |

How it works:
* Emptying: the button, or notification code 179 ("ash box open too long / removed"). Removing the box means it is
  being emptied, so a 179 counts as emptying. Everything within 6 hours after an emptying (e.g. the button press and
  the 179 notification, or several 179) is the same emptying. On the first start the newest 179 in the notification
  history is used. If the operating hours at an emptying older than 6 hours are unknown (no statistics yet), the fill
  level stays unknown until the next emptying or button press.
* Learning: notification code 173 ("ash box full") after an emptying ends a cycle: the operating hours between the
  emptying and the 173. Plausible cycles (a third to 3 times the current value, and 20 to 2000 h) are kept, so even
  a far-off default corrects itself; from 2 cycles on the operating hours per filling are the median of the last 5
  cycles. A manually set value is kept until the next learned cycle replaces it.
* The operating hours at a past time and per day are read from the long-term statistics of the operating hours
  sensor (recorder); without them, values collected by the integration itself are used (a forecast needs at least
  one day of data then).

Limits:
* The "ash box full" warning does not come at a fixed number of operating hours (real cycles e.g. 183 h and 222 h),
  so the fill level and the forecast are estimates; the learned median evens this out over time.
* With the heating off (less than 0.5 operating hours per day, e.g. in summer) there is no forecast.
* The state is stored in `.storage/froeling_connect.<entry_id>.ash_box` and survives restarts.

### Development

```bash
pip install -r requirements_test.txt
pytest
```

> ### DISCLAIMER:
> I am not responsible for any damage that may arise from using this software.  
> Use at your own risk.

## Installation (HACS) - Highly Recommended

1. Have HACS installed, this will allow you to easily update
2. Add [https://github.com/Layf21/hass-froeling-connect](https://github.com/Layf21/hass-froeling-connect) as a custom
   repository as Type: Integration
3. Click install in the Integration tab
4. Restart HA
5. Navigate to _Integrations_ in the config interface.
6. Click _ADD INTEGRATION_
7. Search for _Fröling Connect_
   **NOTE:** If _Fröling Connect_ does not appear, hard refresh the browser (ctrl+F5) and search again
9. Enter your email, password & language when prompted.
10. Click _SUBMIT_

### Polling interval

The measured values are polled every 30 seconds by default. To change this, open the integration and click
_CONFIGURE_ (allowed: 30–600 seconds). The new interval applies immediately, without reloading the integration.
For a log or pellet boiler 60–120 seconds are usually sufficient and halve or quarter the number of API requests
(one request per component and poll).

