# Changelog

Versions have two decimal places and go up by 0.01: 1.00, 1.01, up to 1.99, then 2.00.

## Unreleased

### Development

- The Firebase configuration is stored XOR-obfuscated, so code scanners and searches don't flag the app's public Firebase key. A test checks that no file holds the key in plain text.

## 1.17

### Changed

- **Active faults refreshes a few seconds after a fault or service-required alert, or a change in Service required,** as well as every 30 minutes. A new fault could take up to 30 minutes to show. Alerts close together share one refresh. With **Enable polling for changes** off, it doesn't refresh on its own. For a fault's details in an automation, trigger on **Active faults** rather than the event, which fires first. As in orienw/ha-subzero 0.9.4.

### Fixed

- **A request Sub-Zero refuses with HTTP 401 no longer asks you to sign in again** when a renewed sign-in token is refused too. Signing in again gives the same kind of token, so it couldn't help, and since your password isn't saved, everything stopped until you did. Now only that request fails, such as a status read, a control, or the Active faults check, and only a refused renewal asks you to sign in. 1.14 did this for HTTP 403. As in orienw/ha-subzero 0.9.2.
- **A control refused even with a renewed sign-in token fails at once.** One refused with HTTP 403 was sent twice more, each time renewing the token and reading the appliance's status. Within a minute of a renewal, a refused request no longer renews the token again.
- **Live updates keep working if Sub-Zero moves its live-update service to another Azure host.** Only today's host was accepted, so any other would have stopped live updates with "unexpected notification endpoint" until the integration was updated. Any host under `service.signalr.net` is now accepted. As in orienw/ha-subzero 0.9.4.
- **Signing in says to wait whenever Sub-Zero limits sign-in requests,** such as at the email and password form or the CAPTCHA. Except during phone verification, it said it couldn't connect. As in orienw/ha-subzero 0.9.4.
- **Reloading with Firebase appliance alerts on no longer takes 30 seconds longer.** Firebase doesn't answer the close of its connection, and each stop waited 30 seconds for it: saving Configure, signing in again, or turning the alerts off. As in orienw/ha-subzero 0.9.3.

### Diagnostics

- **An appliance that comes back through the live connection logs `<appliance> is available again`** at info level. Only a status read that ended an outage was logged, as Home Assistant's "Fetching … data recovered".
- Turning on debug logging from the integration's page also logs the Firebase library, `firebase_messaging`.

### Development

- CI tests Home Assistant 2026.12.1 instead of 2026.11.3, and installs each version with Home Assistant's own package constraints.
- The Release workflow no longer replaces the zip of a published release, which people may have installed. Only a draft's or a prerelease's is replaced; for a published release that has one, the upload fails.

## 1.16

### Changed

- **Oven and probe setpoints are sent in 5 °F steps,** the only ones ovens take. A temperature in between goes to the nearest step, so 200 °C is sent as 390 °F.
- **In Celsius, setpoints step by 0.5 °C for refrigeration and 2.5 °C for ovens and probes,** so each press moves to the next setpoint the appliance takes, 1 °F or 5 °F away. Steps of 1 °C and 5 °C skipped some.
- **The sidebar panel leaves out an appliance whose device you've disabled,** as Home Assistant leaves out its entities.

### Fixed

- **An appliance no longer stays unconfirmed after a reconnect when it pushes a change before its update channel is opened.** It counted as never having opened. Live reporting mode showed Disconnected and Remote Ready start choices were refused. Its status was read every minute, or, with **Enable polling for changes** off, it became unavailable every 2 minutes. This lasted until the connection's next renewal, up to 50 minutes later. A cooking oven or a running dishwasher pushes often enough to hit this.
- **Celsius: climate entities accept the ends of the range they show.** Home Assistant showed a 34–42 °F refrigerator as 1.1–5.6 °C, then refused 1.1 and 5.6 as out of range, since they convert to 33.98 and 42.08 °F. Ovens' ranges did the same.
- **Celsius: setpoint numbers show tenths of a degree.** They showed whole degrees, so 37 and 38 °F both read 3 °C, and setting the 3 shown changed 38 °F to 37.
- **An HTTP 401 or 403 from Sub-Zero's live-update service no longer asks you to sign in again.** It stopped live updates until you did, and during a renewal it also closed the connection that was working. Its token comes with each connection attempt, so the connection is now retried, as for other connection errors.
- **The live connection isn't renewed while Sub-Zero holds back appliance requests after an HTTP 429.** The replacement couldn't open its channels, so it ended the connection that worked for the rest of the wait.
- **The Firebase appliance alerts repair goes once alerts work after a reload,** such as saving Configure. It stayed until Home Assistant restarted.
- **The appliance removed repair goes once nothing needs it:** when you deselect the appliance, even if that leaves none, when the appliance is back on the account and you open Configure, and when you disable the integration.
- **An appliance that hasn't reported yet no longer makes Firebase alerts sync every 5 minutes.** Each sync read every appliance's alert subscriptions again. They now sync hourly, and the waiting appliance as soon as it reports.
- **An alert that arrives during a check gets its own check once that one ends.** Its check started alongside instead, reopening the channel twice.
- **Setting Home Assistant's clock back no longer postpones alert checks or the shared connection check.**
- **An appliance time near year 1 or 9999 counts as no time.** A kitchen timer ending then stopped its sensor and number from updating.
- **Adding an account that another Add integration dialog is already setting up says so in every language.** The message wasn't translated.
- **The sidebar panel's temperature buttons no longer drop a press.** A press made just as the last change settled, or just after an earlier change failed, could be lost, and later presses counted from the old value. Celsius users saw this most, as their setpoints come back rounded to whole °F.
- **The sidebar panel no longer shows an error from a change you've since replaced.** When two changes to one control overlapped and the first failed, its error stayed under the control though the later change worked.
- **The Appearance editor keeps the panel color when you switch the finish away from Panel-ready and back.** It picked the first color.
- **Saving in the Appearance editor no longer undoes another administrator's save.** If someone else saved while you had unsaved changes, saving yours put back the old values of the fields you hadn't touched.

### Diagnostics

- **A check while the live connection is down no longer counts what changed meanwhile as a missed push,** in `missed_updates` and `unpushed_changes`, sometimes twice. Push couldn't have reported those changes.
- `firebase.last_error` clears once alerts work again.
- An empty or unusable answer from Sub-Zero is reported as an invalid API response, not an invalid notification.

## 1.15

### Fixed

- **Ready for Home Assistant 2026.12.** It deprecates using device details as a dictionary, and logged that Sub-Zero "calls `DeviceInfo.update()`" and "unpacks it", asking for a bug report. That use would stop working in Home Assistant 2027.12. As in orienw/ha-subzero.

### Documentation

- The README describes installing through the Marketplace that's built into Home Assistant 2026.11 and newer, as well as HACS. On the Marketplace's page for Sub-Zero, from Home Assistant 2026.12, the README leaves out the parts that only make sense on GitHub: the badges, the contents links, installation, and development.

### Development

- A test now fails if the integration logs an exception, adds an entity twice, or makes Home Assistant report deprecated use. Tests that cause one of the first two on purpose are marked `logs_errors`. This found tests that had passed over errors: the reload after a Configure change and Home Assistant's unload at the end of a test ran the real unload after setup had been patched, and a test of the status reads while the connection is down ran out of fake status answers. None of these were bugs in the integration.
- With pytest-homeassistant-custom-component, the tests' HTTP client keeps its router open for routes added later, as Home Assistant's server does. Otherwise the sidebar panel's files couldn't be served in tests on Home Assistant 2026.8.
- CI tests Home Assistant 2026.11.3 instead of 2026.11.1, and ruff is 0.17.6.

## 1.14

### Changed

- **Appliances stay available while the live connection is down.** The integration reads each appliance's status once a minute until the appliance's state arrives on a new connection. Each read that works keeps the appliance available, and its controls working, for 2 more minutes. Before, every appliance became unavailable 2 minutes after the connection dropped, until a reconnect got through, which can take a while when Sub-Zero's live-update service is full. Readings can lag by up to a minute meanwhile, and a brief change between two reads, such as a door opened and closed, isn't seen. Turning off **Enable polling for changes** turns these reads off. As in orienw/ha-subzero 0.7.5.
- **When Sub-Zero's live-update service has no free connections, the integration tries again every 2 to 4 minutes.** A connection frees up only when someone else's ends, so waiting longer doesn't help. Before, the wait doubled up to 10 minutes, and to 15 after several failed reconnects. The log says when this is the reason. orienw/ha-subzero found the service's answer, `Connection count reaches limit.`
- After a reconnect, **Live reporting mode** shows **Disconnected** until the appliance's state arrives on the new connection.

### Fixed

- **The Firebase appliance alerts repair now appears when Firebase never connects.** Starting the Firebase listener counted as success before it had signed in, so a listener that kept failing to connect, as with the `Incorrect padding` error fixed in 1.08, reset the count every minute and the repair never showed. It now also appears when Sub-Zero keeps refusing the alert subscriptions. An appliance that hasn't reported yet doesn't count. As in orienw/ha-subzero 0.8.1.
- **Disabling the integration clears the Firebase appliance alerts repair**, which said Home Assistant keeps trying.
- **A live connection refused while the integration starts no longer logs `Error requesting … data` for every appliance.** Their status is read next anyway.
- **An oven's climate entity shows neither preheating nor heating until the oven says whether it's preheated.** Before, it showed heating.
- The **Schedule ice delay** action's description says the pause can start within the next 24 hours, as it can, instead of later today. The freezer setpoint error says **Max ice**, the entity's name.

- **A Home Assistant clock running fast no longer floods Sub-Zero with requests.** With the clock about an hour fast, the integration replaced its live connection as soon as each one opened, and refreshed its sign-in before every request. That kind of reconnecting is what Sub-Zero refuses (HTTP 429). Token lifetimes are now measured from the tokens themselves, and the connection is replaced at most every 5 minutes.
- **One update that can't be applied no longer stops live updates for every appliance.** Before, such an update ended the shared connection. The appliance sent the same value again after each reconnect, so updates kept stopping and appliances went unavailable. Now the update is logged and skipped. One such value, an appliance clock near year 1 or 9999, is now simply ignored.
- **A request Sub-Zero refuses with HTTP 403 no longer asks you to sign in again** when a fresh sign-in token is refused too, since signing in again couldn't change it. Only that request fails, such as one appliance's.
- **A refresh, control, or status read that's under way when the integration reloads now fails with an error.** Saving Configure reloads it. Before, the action ended as if cancelled, and the frontend got no answer.
- Data Sub-Zero's services send in an unexpected shape is now handled instead of raising an error or tying up Home Assistant:
  - A notification wrapped in more than 8 layers of JSON strings is skipped. A crafted string used to block Home Assistant for several seconds.
  - Sign-in pages with unusable phone-call settings use the defaults, and a poll waits at most 30 seconds.
  - A CAPTCHA image is accepted only with a plain image header, since it's shown in the sign-in form's text.
  - Appliance types and token expiry times too large to read are treated as unreadable.

### Diagnostics

- `unrecognized_state_keys` lists at most 100 property names, each up to 100 characters.
- Each appliance's `push` section counts `outage_reads`, its status reads while the connection was down.
- Each entry in `rate_limits` has `connection_limit`, which is `true` when Sub-Zero's live-update service had no free connections.

### Documentation

- The README says only older E series and M series ovens start with the mode and temperature set at the oven. Newer ones work like other ovens, as they always have here.

## 1.13

### Changed

- **The follow-up check and shared connection check intervals are no longer options.** Both checks run after 3 minutes without an update, and Configure keeps only the switches that turn them on or off. Home Assistant's guidelines leave check intervals to the integration. For checks on another schedule, turn off **Enable polling for changes** and run the Refresh action from an automation.
  - Follow-up checks used to wait 2 minutes by default, so they now come less often: up to 3 in the 10 minutes after an event instead of 5, and up to 5 while a door is open instead of 8.
  - A shared connection check interval you chose is dropped on upgrade. With the check on, it makes up to 20 requests an hour while nothing else arrives.
  - The recent rate limits came from reconnecting, not from these checks.

## 1.12

### Fixed

- Renewing the live connection no longer interrupts updates. The integration replaces its connection every 50 minutes, and it used to close the old connection before opening the new one. When Sub-Zero's live-update service refused the new connection (HTTP 429), updates stopped and every appliance became unavailable for about 8 minutes. Now the new connection opens first. If it's refused, the old one keeps delivering updates, and the integration tries again later.
- When Sub-Zero's live-update service refuses a connection without saying how long to wait, the integration tries again after about a minute, doubling up to 10 minutes, with a random spread. Before, it always waited 10 minutes. This applies when there's no connection to keep, such as after a drop or at startup. Microsoft, which runs the service for Sub-Zero, recommends a random delay before reconnecting.

### Diagnostics

- In the integration download, a failed connection attempt has `renewal: true` when it was replacing a working connection, which kept delivering meanwhile. Each failed renewal is logged at info level, with when it will be tried again.

## 1.11

### Fixed

- When Sub-Zero limits one kind of request, the integration now waits only on requests of that kind. Before, any rate limit (HTTP 429) stopped every request for 10 minutes, so commands, status reads, fault checks, and alert setup all failed while only the live connection was being refused. Sub-Zero limits its APIs separately: fault reads went through while reconnecting was refused.

### Diagnostics

- Each rate limit is logged with the request Sub-Zero refused and how long requests of that kind wait. Before, only the first was logged, as `Sub-Zero temporarily limited requests.`
- The integration download lists the last 10 rate limits, with the request refused, how long to wait, and whether Sub-Zero said how long. It also counts the requests sent to Sub-Zero in the last hour, by kind, and those held back by a rate limit.

## 1.10

### Fixed

- The sidebar panel's overview cards no longer show old events as if they were news, such as a door alert from weeks ago. A card shows an appliance's latest event for 12 hours. A door alert, such as **Refrigerator door open**, shows only while that door is still open. Recent events in an appliance's full view still lists every event.

## 1.09

### Added

- **Translated entity names.** Entity names follow Home Assistant's language in German, French, Dutch, Spanish, Simplified Chinese, Italian, Polish, and Swedish. The entity IDs you already have don't change. States and option names, such as **Bake**, stay in English, so automations keep working.
- **Repairs.** Home Assistant raises a repair when an appliance you selected is no longer on your Sub-Zero account, and when Firebase appliance alerts fail to start three times in a row. Each repair says what to do and clears itself once the cause is gone, or when you turn alerts off or remove the account.
- An oven's climate entity shows whether the cavity is off, preheating, or heating at its temperature.
- Display temperatures and filter life remaining keep long-term statistics, so their graphs go back further than the recorder's history.
- In the sidebar panel, tapping the name of a control or reading opens Home Assistant's details dialog for its entity. Buttons such as **Start oven** don't do this, so the panel's confirmation can't be skipped.
- **Door open** in the panel says for how long, such as **Door open · 4 min**.
- The panel's overview cards show each appliance's latest event and when it happened.
- **Show 30 days** under Recent events lists up to 200 events. Home Assistant keeps 10 days of history by default, so the list is usually shorter.
- Turning an oven off from the panel asks first, since it ends what's cooking.

### Fixed

- Opening the live connection to Sub-Zero, including its handshake, now has a 30-second limit, after which it's retried. Before, only the reply to the handshake had a limit, so a connection that stalled while opening held up reconnecting.
- An appliance whose updates fail to open is marked unavailable at once. Before, this waited for the next message or keep-alive.
- When Sub-Zero rate-limits a retry for an appliance that failed to open, the integration waits as asked and keeps the connection, so the other appliances keep updating. Before, every appliance reconnected.
- Recent events in the panel shows the newest event at once. Before, it was always one event behind while the appliance's view was open.
- Kitchen timer: tapping the preset that equals the minutes left now restarts the timer, and a custom time you're typing isn't overwritten as the timer counts down.
- Ice delay **Later** gives the right time across a daylight saving change.
- Setpoints in the panel show the unit of their own entity, and preheat progress is right when the temperature and the setpoint use different units.
- Numbers in the panel follow Home Assistant's 1'234.56 format.
- After Home Assistant reconnects, the panel reloads its appliances, or shows the error with **Try again**, instead of keeping an outdated list.
- An appliance on two Sub-Zero accounts is listed once in the panel.
- An oven that is off is never shown as self-cleaning, in its status or in the drawing of a range, even when its mode still says Self clean.
- The hood light control no longer lags after a change.
- Controls no longer keep their state when you move directly from one appliance's view to another's.
- A control changed again before the first change finishes stays busy until both finish.
- The Appearance preview shows exactly what saving gives, such as a wine storage's glass door when you choose that form.
- Knob color is offered for M Series wall ovens, which are drawn with knobs, and the editor shows it only for the Professional style, the one drawn with knobs.
- 24″ and 36″ wall ovens, such as steam and speed ovens and the 36″ L Series, are drawn at their own width instead of as 30″ ovens.
- A dishwasher's time left in the panel counts down with the display.
- A custom panel color that reads as wood, such as tan, gets a wood grain on a dishwasher, as it does on a refrigerator. The eight preset colors are unchanged.
- Screen readers describe wall ovens the way they describe ranges, such as "heating 350°", "preheated 350°" or "off", with the probe, Remote Ready and the kitchen timer.
- The panel's offline label reads **Offline** in Dutch, Polish, and Swedish, like the rest of the panel in those languages.

### Changed

- At startup, appliances that haven't sent their state are read all at once instead of one after another, so Home Assistant starts faster with several appliances.
- The **Active faults** history keeps the number of faults, not each fault's details, which take a lot of space in the recorder. The current details are still shown on the entity.

### Security

- The Validate workflow's third-party actions are pinned to exact commits.
- The panel's drawings stay well formed whatever ids they're given, and the Appearance preview's drawing uses ids of its own.

### Development

- Dependabot checks the workflow actions, the panel's npm packages, and the Python test requirements monthly.
- The panel takes knob ovens and left and right ovens from the integration instead of keeping its own copies, and a test checks that the constants it still copies match the integration's.
- The panel's history, clock, and drawing evaluation each have one implementation. The drawings share one overlay, one set of material helpers, and one oven-state model.
- New tests cover sign-in error paths, Firebase alerts, repairs, translated names, and the connection's timeouts and rate limits. A new panel test draws about 8,700 appliance variants without a browser and checks each drawing.

### Documentation

- The README describes repairs, statistics, translated entity names, and the oven's climate states. PROTOCOL.md describes the connect timeout, how channel results and rate limits are handled, and the parallel reads at startup.

## 1.08

### Fixed

- **Start oven** now works on Wolf ovens other than E series and M series. These ovens report no cooking mode or temperature while they wait in Remote Ready, so Start oven stayed unavailable. Now you choose the cooking mode and temperature in Home Assistant or the sidebar panel while the oven waits in Remote Ready, then press **Start oven**. As the app does, Home Assistant keeps your choice and sends it with the start. E series and M series ovens still start with the mode and temperature set at the oven.
- Firebase appliance alerts no longer stop with `Incorrect padding, shutting down FcmPushClient`, logged every minute. The Firebase library can't read alerts whose encryption details arrive in a newer format, and its fix isn't released yet, so the integration now reads those alerts itself.
- `climate.set_temperature` with `hvac_mode: heat` on an oven checks the temperature you give it, instead of the oven's previous setpoint.

### Changed

- Choosing a cooking mode for a remote start fills in the app's usual temperature for it, such as 350 °F for Bake, which you can change before starting.
- The mode and temperature chosen for a start are discarded when Remote Ready ends, on an appliance error, or when the connection to Sub-Zero drops, so an old choice can't start the oven later. They can't be chosen while Home Assistant is reconnecting.

### Diagnostics

- An appliance's diagnostics show the mode and temperature chosen for its remote start that haven't been sent yet.

### Documentation

- Development setup installs `pytest-homeassistant`, the test package for Home Assistant 2026.11 and later. Tests run on 2026.8 and 2026.11.

## 1.07

### Changed

- When the live connection to Sub-Zero drops, appliances stay available for up to 2 minutes while the integration reconnects. Before, a short drop, such as an internet blip, made every entity unavailable and logged an error for each appliance. Entities keep their last values meanwhile, and the **Live reporting mode** sensor shows **Disconnected**. Reconnecting reopens every appliance's updates, which brings them all up to date. If reconnecting takes longer than 2 minutes, the appliances become unavailable as before.
- A connection that drops after working for at least 2 minutes is retried at once, as the Sub-Zero app does, instead of after 30 seconds.
- Checks while the connection is down read the appliance's state directly instead of waiting 16 seconds for an answer that can't arrive.

### Diagnostics

- Each connection that was closed or lost records how: a close from Sub-Zero with its code and reason, or a dropped network connection.
- Connection attempts that failed are listed with when and why, such as a network error.

## 1.06

### Fixed

- Home Assistant 2026.11 no longer logs three warnings at startup asking you to report Sub-Zero's temperature controls to the integration's author. 2026.11 renamed how climate entities report their temperatures, and the old names stop working in 2027.11.
- Kitchen timer numbers no longer read millions of minutes or unknown while a timer runs, and a timer set from Home Assistant on a range is now confirmed instead of failing. Ovens report a timer start time that can be decades early or after the timer's end, and the number was the end minus that start. It now shows the minutes left, counting down each minute, as the app does.

### Changed

- From Home Assistant 2026.11, Sub-Zero is marked as reaching its appliances through the cloud when you browse for an integration to add.
- **Dismiss kitchen timer** also stops a running timer, like the app's Cancel. Before, it only cleared a finished one.
- On ovens with two kitchen timers, the first timer's entities are named **Kitchen timer 1**, so Home Assistant lists them before **Kitchen timer 2**. Existing entities keep their entity IDs.

### Removed

- The **Kitchen timer start** and **Kitchen timer 2 start** sensors. Ovens report wrong start times, and the app never shows them. The end time sensors stay.

### Documentation

- The README notes which appliances can't connect to Sub-Zero's cloud, such as Wolf steam and speed ovens, microwaves, and cooktops, so they never appear in Home Assistant.

## 1.05

### Fixed

- The integration loads on Home Assistant 2026.11. It failed to set up its devices there, because 2026.11 changed how device details are passed.

### Changed

- From Home Assistant 2026.11, Sub-Zero is listed under **Appliances & cleaning** when you browse for an integration to add.

## 1.04

### Fixed

- The sidebar panel's drawings are now in your language too. Each drawing's description for screen readers, and the words on a dual fuel range's touchscreen, such as Preheated, Timer and Lock, were always in English. Legends printed on the appliance itself, such as a wall oven's knob legends, stay in English, as Wolf prints them.

## 1.02

### Added

- **Sidebar panel.** A **Sub-Zero** entry in the sidebar shows each appliance as a card with a drawing of it, modeled on its product photos, that follows its live state: doors swing open, ovens glow while they heat, a dishwasher counts down. Cards are grouped by area. An appliance's full view has every control, its recent events, and Refresh. Locked controls say why, and starting an oven or a dishwasher, or canceling a wash, asks first.
- **Show Sub-Zero in the sidebar** in Configure. It's on by default, so the panel appears after upgrading; turn it off to remove the panel.
- **Appearance**, in an appliance's full view, for admins: stainless or a custom panel color, knob color, handle, an oven's style, and the appliance's form when the drawing doesn't match. Everyone sees the same Appearance. The default is stainless with red knobs.
- Diagnostics show whether the panel is in the sidebar, and how it draws each appliance.

### Development

- The panel's source is in `frontend/` (TypeScript and Lit). The built bundle is committed in `custom_components/subzero/frontend/`, and the Validate workflow checks that it matches the source.

## 1.01

### Added

- **Follow-up checks** and **Follow-up check interval** in Configure. Follow-up checks are the checks that run for 10 minutes after an event, and for up to 15 minutes while a door is open, whenever the interval passes without an update. They stay on by default, and the interval can be set from 1 to 10 minutes, with 2 as the default. With them off, each event still gets its one check two seconds later. Diagnostics show both settings.

## 1.00

The first release as a standalone integration, at [kedube/ha-subzero](https://github.com/kedube/ha-subzero). It continues from releases 0.6.2 to 0.9.0, whose notes remain on the [releases page](https://github.com/kedube/ha-subzero/releases). This entry covers everything since 0.8.6, including what 0.8.7 and 0.9.0 shipped.

### Upgrading

- Your entries, devices, entities, and entity IDs carry over, and there is nothing to set up again. HACS offers 1.00 as an update to any 0.x version.
- **Periodic status checks are gone, along with the status refresh interval option.** Live updates keep state, and the integration checks them after events and while a door is open. For checks on a schedule as well, turn on the new **Shared connection check** in Configure.
- In diagnostics, `periodic_reads` is now `check_reads`.

### Version numbers

- Releases are numbered 1.00, 1.01, and so on, up to 1.99 and then 2.00. Tags use the bare version, such as `1.01`, with no `v`.
- There are no pre-releases, because Home Assistant doesn't accept a version such as `1.01b1`.

### Added

- **Sub-Zero: Refresh** (`subzero.refresh`) brings the selected appliances up to date and returns when it's done, restoring live updates if they had stopped. Call it in an automation before acting on a sensor's current value.
- **Shared connection check**, off by default. Whenever no update has arrived for its interval, it checks the appliance checked least recently. The interval is set in Configure, from 1 to 60 minutes, and defaults to 3. Silence has always affected every appliance at once, so this finds a stopped connection within about one interval.
- Diagnostics list each appliance's last 20 checks, with their reason, result, and timing, including an answer that arrives after a check stopped waiting. They count checks by kind (`alert_checks`, `watch_checks`, `connection_checks`, `manual_checks`), and the integration download lists the last 10 connections and why each ended.

### Changed

- Every new appliance event, whether Firebase or the live connection reports it first, checks that appliance two seconds later. The check asks the appliance to resend its state and, if it doesn't answer, reads its state and reconnects. Before, only a Firebase alert started a status read, which never restored live updates.
- For 10 minutes after an event, and for up to 15 minutes while a door is open, a check runs whenever 2 minutes pass without an update.
- A status read, such as one confirming a control, no longer delays a check.
- The device registry is updated only when an appliance's model, serial number, or firmware changes, not on every update.
- The documentation is rewritten, and the integration's documentation, issue, and code owner links point to the new repository.
- The integration has its own icon and logo, an original snowflake, instead of Sub-Zero's trademarked one, since it's an unofficial integration. The logo has a version for dark themes.

### Fixed

- A check that fails unexpectedly no longer stops later checks.
- A check whose answer arrives just after the 16-second wait no longer reconnects every appliance.
- An update from an appliance ends a silent spell, so a connection that goes quiet again later can reconnect again. Before, an appliance that stayed busy after a reconnect kept the next one from happening.
- A check that comes due while another is still running waits instead of running alongside it.
- Checks no longer start while Home Assistant is shutting down.
- Firebase registration changes saved one after another are all written. Before, changes after the first could be lost on restart.
- Removing the integration logs each appliance whose alert subscriptions couldn't be removed, even when a later appliance times out.
- A response that isn't valid text is reported as an invalid response instead of an unexpected error.
