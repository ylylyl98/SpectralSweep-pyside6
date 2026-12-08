# Local WinUSB InGaAs acquisition

The Windows 64-bit SpectralSweep app can acquire from the tested ST133/InGaAs
through a private 32-bit process. The local backend acquires the InGaAs
detector frames, and LightField controls the spectrograph's center wavelength,
grating, and output route.

### Select the camera on the attoDRY1000

In **Instruments → Spectrum Detector**, set **Physical station** to
**attoDRY1000 (shared spectrograph)**. The app saves this choice on this PC.
If a spectrum detector is already online, disconnect it before changing stations.

Under **Measurement setup**, choose **PIXIS — front exit** or
**InGaAs — side exit (Local WinUSB)** and click **Connect**. To select a
camera that is already online, click **Use setup**. Both cameras use the same
LightField spectrograph.
If LightField opens with an empty experiment, load the experiment containing
the spectrograph, then click **Use setup** for PIXIS to apply its front exit
or **Connect** for InGaAs to apply its side exit.

### Measure with both cameras in one plan

Connect both setups first (PIXIS, then InGaAs) so both are online. In
2D/MegaSweep, choose the **Setup** for each optical condition. In Dual Gate
and presets, add one **Measurement setup** loop row and set it to
`PIXIS, WinSpec`. An **InGaAs** column then appears next to the **PIXIS**
column for **Center Wavelength (nm)**, **Exposure Time (ms)** and
**Accumulations (EPF)**. The PIXIS column holds the PIXIS values and the
InGaAs column holds the InGaAs values. An empty InGaAs cell means InGaAs uses
the same value as PIXIS for that row. All other rows (stage, rotation) are
shared by both cameras. With only one setup selected the InGaAs column is
hidden and the table looks as on other stations.

The InGaAs column uses the row's Group, so you can zip Exposure Time with
Stage Position in one group and keep the setup row in its own group. Putting
Exposure Time in the same Group as the setup row still works but is no longer
needed.

By default the whole plan is measured with one camera, then the exit switches
once and the plan runs again with the other. To switch once per value of an
outer loop (for example per stage position), set the execution order so the
Measurement setup group sits inside that loop. Switching at every gate point is
refused: the setup group must stay outside Gate points. The remaining-time
display adds a 20 s allowance for each exit switch. The log shows the number of
exit switches at the start and the active detector at each switch.

Before each detector's block, the scan switches the spectrograph exit itself
and continues only after LightField reads back the requested exit (Front or
Side). Within a block the exit is only verified, never repaired, so if someone
changes it by hand the scan stops. The two cameras are measured one after the
other, not simultaneously (unlike the attoDRY2100 PIXIS + Andor pair).

First live run:

1. With both setups online, click **Use setup** for each in Instruments and
   confirm in LightField that the exit mirror actually moves and the readback
   shows Front/Side.
2. Run a two-point plan with one PIXIS and one InGaAs condition and watch the
   exit change before each block.
3. After a PIXIS block, confirm the InGaAs detector temperature is at its
   setpoint before trusting data. When the temperature gate is on
   (`locked_at_setpoint`), preparing the InGaAs recipe at the start of the plan
   (and again at each switch) reads the controller once and stops the plan if
   the detector is not cold. The manual **Allow warm acquisition** override does
   not apply here. If no native session is open yet, no reading is available and
   the per-exposure gate still applies.
4. Confirm an InGaAs wavelength calibration exists for the grating and centre
   used. Otherwise the pre-scan check stops the plan before any gate voltage is
   written.
5. Check that the saved files label each spectrum with the right detector.
6. Time the real exit switch and compare it with the 20 s allowance used in
   the remaining-time estimate (`EXIT_SWITCH_ALLOWANCE_S` in
   `app/optical_station.py`). Adjust it if it is far off.

### Exposure and gain on the bound v9 controller

The OMA V:512 uses the side exit on this station. In Spectrum, **Acquire 1D**
returns one spectrum. **Run 1D** updates the plot with successive completed
spectra until **Stop**. A matching wavelength calibration provides the axis
in nm. Dark subtraction is optional.

The v9 runtime accepts single-frame integration requests from **0.020 ms to
4,294,967.295 ms** in **0.001 ms** increments. The ST133 timer quantizes the
request. Exported native metadata records the requested time, the vendor
driver's readback and the programmed timer. Multiply `exposure_timer_ticks_100ns`
by 0.0001 to obtain milliseconds. Spectrum also shows the programmed time in
the acquisition details. For example, a 5,000 ms request programs 4,992 ms.
The upper endpoint comes from the native request field. Offline tests
exercise that setting without a full-duration exposure.

With Local WinUSB InGaAs selected, choose **Settings → Instruments → InGaAs
gain**. **Low (X1)** and **High (GAMMA)** correspond to WinSpec gain values
1 and 3. High matches this station's original configuration. Changing the
selection applies to the next acquisition or scan recipe. **Save config to
disk** remembers it for subsequent launches. Both driver gain getters and
the completed USB head-configuration word are checked before exposure.
Each raw frame carries the gain evidence with the exposure evidence.

On this station, detector-only tests returned five 512-pixel frames. The
0.5 ms and 10,000 ms requests programmed 0.4992 ms and 9,984 ms respectively.
The short frame contained zero counts throughout, and seven pixels saturated
in the long frame. At a fixed 100 ms, High → Low → High produced maximum
counts of 2,486 → 4 → 2,474 with matching gain readbacks. Each session
closed normally. The count values describe the lamp and detector conditions
of that test.

The private v9 transfer bundle is `ST133-InGaAs-Win11-x64-v9-microseconds.zip`.
Installation and selection use the same steps as other portable releases,
with `--version v9` and `use-runtime v9`. Acquisition and temperature
readout use the same selected runtime.

For moving the same detector/controller to another Windows 11 x64 PC, use the
[portable v6 installation guide](st133-new-pc-setup.md). The v5 instructions
below describe the original tested computer. A local v6 binding selects the
portable release without replacing that original installation.

The v5 release supports **integer 10–1000 ms exposures, 1–100 software
accumulations, and 512 × 1 raw uint16 subframes**. Accumulation sums in uint64
and displays the mean per exposure; exports retain every raw subframe and its
identity. Physical validation below covers accumulation counts 1, 2, 5 and 10;
the full 100-frame bound has not been exercised on hardware.
The first explicit Acquire 1D or Add spectrum starts a private helper
and initializes the camera once. Later requests at the same exposure reuse that
connection. A changed exposure normally closes and reinitializes the session;
it adds initialization time. The native exposure is read back before and after
initialization. Each
frame still requires its own START, STOP, USB drain, joined workers and verified
transport bytes before publication. Disconnect closes the native session and
verifies destruction and process exit. Empty idle sessions remain connected.
Applying settings prepares the detector. The Spectrum buttons apply the
recipe before each manual capture. A measurement scan applies the recipe
before acquiring a separate spectrum at each point.

The v7 runtime supports both acquisition and idle temperature readout through
the selected local binding. Cooler settings are managed separately.
Single-detector measurement pages can request one 512-pixel spectrum per point.
Spectrum can repeat verified 1D acquisitions when the connected runtime
advertises preview support. The local detector provides 512 × 1 frames.

## Installation on the tested computer

The persistent runtime is pinned in `app/devices/winusb_persistent_runtime.json`.
Every runtime file must match. Original vendor binaries remain outside Git.
On this tested computer the reviewed build is `tmp/persistent-builds/p011/runtime`:

```powershell
.venv-pyside6-313/Scripts/python.exe tools/winspec/install_local_winusb.py --persistent --source-runtime tmp/persistent-builds/p011/runtime
```

Installation copies verified files into
`.runtime/winusb-ingaas/runtime-v5` inside this checkout (ignored by Git). This
location is shared by normal and packaged launchers. It does not install a
driver, modify the source bundle or replace an existing installation. It opens
no device. This release is bound to the tested A010 controller, USB location
and controller/detector EEPROM identities; it is not a generic ST133 release.
It must not be pointed at PIXIS/A026.

Earlier runtimes, including v4, and the frozen diagnostic source tree are retained. Rebuilding
uses `tools/winspec/build_persistent_winusb.py --baseline-root <usb_compat>
--output <fresh directory>`. It requires the pinned original source/runtime
artifacts and local x86 compiler recorded by the builder. The build runs only
fake-transport tests and compiles, but does not execute, the physical helper.
Each rebuilt candidate needs a matching reviewed manifest before installation.

## Use

1. Release the ST133 USB device from the XP VM so Windows owns it with WinUSB.
2. Start the updated SpectralSweep app. Select the InGaAs + LightField setup.
3. In the connection settings, choose **Local WinUSB — 1D acquisition
   (experimental)** under **InGaAs acquisition**. The XP address field is used
   by the XP backends.
4. Connect the required devices and load the correct spectrograph experiment
   in the existing LightField session. Check the physical InGaAs output route.
5. In Spectrum, select the center wavelength, exposure and accumulation count,
   then **Acquire 1D**. Use **Save current…** to export the mean spectrum, all raw
   subframes and their metadata. The initial recipe remains 100 ms / 1 exposure.
   Legacy helpers continue to expose only their fixed 100 ms / 1-frame controls.

Reusable Local WinUSB runtimes also support **Spectrum → Run 1D**. The initial
Apply configures the active setup. Each subsequent spectrum verifies the same
optical settings, submits a separate capture, and waits for its result before
requesting another. Changing the verified route stops preview. **Stop** cancels
the current request, retains the last completed spectrum for **Save current…**,
and keeps the detector busy until native cleanup finishes. Unsaved native data
remain available subject to the bounded cache. Preview stops before acquiring
another frame when that cache reaches capacity.

For a point-by-point measurement, use the active InGaAs detector in Dual Gate,
2D Sweep, Motion Sweep, or MCD. BFP supports **Bin all**. Each requested point
has its own exposure or accumulation batch. The software checks acquisition
receipts and optical readbacks. Physical frame freshness across changing
experimental conditions still needs a controlled dark/bright test on the
measurement station.

### Wavelength calibration

Use the WinSpec InGaAs wavelength calibration page with the local detector
connected. A saved calibration applies when the live detector and optical
settings match its recorded setup, including the grating and output route.
Fixed calibration applies at its validated center and across its fitted pixel
range. Broad calibration applies within the independently validated center
intervals and pixel coverage. The broad workflow sweeps 900–1700 nm and
uses the portions it validates.

An SP-500i grating model computes the wavelength of each of the 512 native
detector pixels at the actual center readback. The calibration details give the
RMS and maximum measured line residuals in nm and the center span they validate.
Spectrum acquisition uses the same model for the matching detector,
spectrometer, grating and exit.

**Automatic physical model.** "Calibrate all gratings" acquires a small, fixed
set of centers per groove density (the plan lives in
`app/auto_physical_calibration.py`, `SWEEP_PLANS`) and saves one physical
SP-500i model per grating when it validates. Centers (nm), fit / held out:

| lines/mm | fit centers | whole held-out centers | positions |
|---|---|---|---|
| 300 | 1000, 1150, 1300, 1450, 1600 | 1100, 1250, 1400 | 8 |
| 600 | 950, 1150, 1300, 1400 | 1050, 1200, 1350 | 7 |
| 1200 | 950, 1100, 1200, 1300 | 1000, 1150, 1250 | 7 (stays within 1400 nm) |

These were chosen offline from the real 2026-12-04 frames: they avoid
centers below 950 nm (no reference lines) and the weak, long-exposure centers
above 1600 nm; second-order lines supply the long-wavelength evidence. The
1200 lines/mm plan is not yet measured on real frames. A grating density
without a plan falls back to the dense 900-1700 nm rule (centers at 900,
1000, ... fit; 950, 1050, ... held out).

1. Frames that pass the strict blind matcher bootstrap an initial geometry.
   They only seed it; they never enter the final fit or the held-out check.
2. The fit centers fit the five geometry parameters. Every detected peak is
   predicted with the current geometry and assigned to a reference line within
   a shrinking window that ends at the 0.2 nm tolerance. The reference adds
   first-order lines at 650-850 nm and second-order images (2 x wavelength) of
   the visible Ne lines in `LightField-SourceSpectra.xml` to the NIR list. A
   peak with no line in the window stays unassigned and a peak with two
   candidate lines is dropped; nothing is forced. A frame with fewer than half
   of its peaks explained contributes nothing.
3. The held-out centers never enter the fit. They are assigned with the
   training-only geometry and must independently give RMS and max residual
   within 0.2 nm, with at least 6 lines spanning 128 pixels per center and at
   least 2 centers spanning 100 nm and 256 pixels. One failing center rejects
   the model; nothing is saved.

The automatic flow no longer builds the dense piecewise "broad" record; saved
broad, fixed-center and full-detector records still load and apply when no
physical model exists for the same grating, detector and exit. The broad
record is still built automatically as a fallback only when the detector
identity cannot support an SP-500i model.

A saved physical model gives the wavelength axis at every center the grating
can reach, for all 512 pixels, including pixels whose wavelength is outside
900-1700 nm. The 1200 lines/mm grating ends at 1400 nm and zero order stays in
pixels. The axis carries the same status as any calibrated axis
(`calibration_status` is the record kind). The record keeps the held-out
centers that validated it (`center_intervals_nm`) as evidence. The calibration
details show the check RMS and max.

All consumers use one resolver (`resolve_calibration` in
`app/wavelength_calibration.py`): Spectrum acquisition and scan acquisition
(MegaSweep, sweeps, dual-gate and station sequences through
`WinSpecScanAdapter`). For a grating identity the newest physical model
(SP-500i or physical grating model) whose evidence re-validates supplies the
axis at every reachable center. Fixed-center, full-detector and broad records
apply only when no physical model gives an axis, newest first. Without any
matching record the axis stays in pixels, as before.

For a calibrated 1D acquisition, **Save Current** writes the wavelength
and its original intensity as `wavelength_nm,intensity_counts`. The
companion experiment metadata retains the model and the raw detector frame.
Wide scan CSVs use the calibrated wavelength values as spectral column names.

Applicable calibrations produce wavelength coordinates in nm for the covered
bins. With no matching calibration for the current setup and center, spectra
use native detector pixels 1–512. Wide CSVs label those columns `pixel_1`
through `pixel_512`. XP calibration records retain their XP detector identity.

### Temperature readout with v7

The v7 temperature readout uses the same bound ST133 and the same USB owner
as acquisition. The active local setup starts temperature monitoring automatically
while idle and can reopen the session after a measurement ends.
**Read temperature** requests an immediate update. Polling pauses
during measurements. The temperature label is amber when unlocked or when a lock
flag has no programmed setpoint behind it, and green on a fresh lock at a programmed
setpoint (exact texts under Label texts below). Stale or paused readings use a
neutral color.
Releases v7–v9 only read; they never write the cooling target (see v10 below).

**Unlocked** can provide a controller estimate in °C. **Locked** reports the
controller's lock flag (status register 0x42, bit 0 clear), which is relative to
whatever target the controller currently holds. The controller has no readback of
that target or of the temperature while locked. On v7–v9 the label therefore says
**lock flag set · setpoint not programmed** in amber, with the EEPROM factory
default (entry 0x2038) shown only as a reference.
When unlocked, the app distinguishes the **warm limit** (about −25 °C or warmer)
from the **cold limit** (about −152 °C or colder). Each label gives the limit of
the controller conversion. The exact temperature beyond either limit is unknown.
In the earlier room-temperature test, eleven zero readings
mapped to −25 °C. That value was the upper endpoint. Numerical accuracy still
requires an independent temperature reference under the actual cooling conditions.
Plot the lock flag separately from numeric readings and leave gaps where the
controller supplied no estimate.

### Cooling setpoint with v10

WinSpec programs the cooling target every time it starts. Releases up to v9
blocked that write, so after a controller power-on the ST133 regulated at its
power-on target near the warm end of the scale. In the December 3, 2026 cooldown
the estimate reached −26.5 °C, settled at −26.0 °C and the controller then
reported **Locked** there for an hour; the detector was not near −100 °C.

v10 sends the same single command as the original driver once per native
session, after initialization and before `ready.json`: register 0x46 ← 150,
which is (−25 − (−100)) / 0.5 for this type-10 controller. The value is fixed;
any other count, and ordinary output to 0x46, stays rejected. The helper refuses
to write unless the status word shows thermal mode 1 before and after, and unless
the original setter's alternative branches do not apply to the attached head.
`ready.json` carries `setpoint_protocol`, `setpoint_count` and `setpoint_c`; the
app requires them to match the selected release before it uses the session.

In the first live run the status word changed from 0x8686 (locked) to 0x8787
(unlocked) across the write, and the estimate then fell from −26.0 °C at about
1.5 °C per minute, matching the WinSpec cooldown recorded on September 25, 2026.
While cooling, the label reads `InGaAs Unlocked · controller estimate -50.0 °C →
-100.0 °C` in amber. Once the controller reports Locked it reads `InGaAs Locked at
setpoint -100.0 °C` in green (all texts under Label texts below). The setpoint is
what the session wrote, as in WinSpec; it is not read back from the controller,
and absolute accuracy of the scale still has no independent reference.

Every validated readback, from idle polling or from the pre-exposure check, is
appended to `.runtime/winusb-ingaas/temperature-log/<UTC date>.jsonl`: one file per
UTC day, one JSON object per line with `time_utc` and the readback receipt (state,
estimate, setpoint, status words before and after, raw sample words). When the
first readback of a new UTC day creates that day's file, only the newest 30 daily
files are kept; a day without readbacks has no file. A failure to write the log is
ignored, so a full disk cannot fault the detector session.

```powershell
.\.venv-pyside6-313\Scripts\python.exe -m tools.winspec.migrate_winusb install --version v10 --zip C:\Transfer\ST133-InGaAs-Win11-x64-v10-setpoint.zip
.\.venv-pyside6-313\Scripts\python.exe -m tools.winspec.migrate_winusb use-runtime v10
```

The setpoint stays in the controller until it is powered off; v10 rewrites it at
each session start, so no manual step is needed after a power cycle.

### Temperature gate before each exposure (v10)

With a v10 runtime the app refuses to start an exposure unless the detector is at
the programmed target. A refused acquisition fails with, for example:

```
Detector is not cold: controller reports unlocked at -51.5 C; acquisition requires the detector at -100.0 C
```

No exposure is started, and the idle session stays connected and usable. Try again
once the label shows the detector cold. The same message form appears for
`range endpoint` and for `locked at -26.0 C`.

The rule (`TEMPERATURE_LOCK_TOLERANCE_C` = 2.0 °C; target −100.0 °C) is evaluated
on one controller readback taken in the same native session just before the
exposure is requested:

| Controller reports | Exposure |
| --- | --- |
| Locked, sampled value within ±2.0 °C of the target (−102.0 to −98.0 °C) | allowed |
| Locked, no sampled value supplied (lock reached while sampling) | allowed |
| Unlocked, estimate at or below −98.0 °C (target + 2.0 °C) | allowed |
| Locked, sampled value outside ±2.0 °C of the target (for example −26.0 °C, the power-on target) | refused |
| Unlocked, estimate warmer than −98.0 °C, or no estimate | refused |
| Range endpoint | refused |

A lock flag only means "at whatever target the controller holds", so a Locked
state far from the programmed target is refused. The opposite case is allowed on
purpose: the controller drops the flag for minutes at a time while the detector
sits a degree or so below target (seen under WinSpec at −101.0 and −101.5 °C), so
an Unlocked reading at or below the target plus 2.0 °C still passes. The Locked
rule also refuses a sampled value colder than −102.0 °C.

The gate sits in the shared acquisition path, so it applies to Acquire 1D, Run 1D
and every point of a scan, and to each accumulated subframe. A passing readback is
reused for later exposures of the same native session for 20.0 s
(`TEMPERATURE_GATE_REUSE_S`). A failed readback is never reused. A new native
session (a changed exposure or gain, a reconnect, a session renewed after a lost
frame) or a reading older than 20 s triggers a fresh readback. Frames that reuse a
reading carry the earlier reading's `readback_request_id`.

Only runtimes that program the setpoint (v10) are gated. v7–v9 keep the previous
behaviour: no gate, no `temperature_policy`, and frames recorded as unverified. For
a gated runtime the connection warning reads "Local WinUSB programs the cooling
target at session start and requires Locked at that target before each exposure."

Policy `monitor_only` (config key, below) keeps the readback, the record and the
warming notice but never refuses an exposure; the acquisition line then says
`temperature recorded, not enforced`. Use it only when a warm detector is
intended, for example mechanical or optical alignment before cooling, or while
diagnosing the temperature readback itself. Do not use it for data meant for
analysis: frames taken warm are saved with `verified: false`, but nothing stops
the run.

The policy is a normal app setting. With the app closed, add the key to the `lf6`
object of `%APPDATA%\SpectralSweep\config.json` (or the file named by
`SPECTRALSWEEP_CONFIG_PATH`):

```json
"lf6": { "local_winusb_temperature_policy": "monitor_only" }
```

Valid values are `locked_at_setpoint` (default) and `monitor_only`. The value is
read when the local detector connects, so reconnect after changing it. Any other
value stops the connection with `Unknown local temperature policy`. The app does
not read `config.local.json` for this key.

#### Allow warm acquisition (manual override)

Cooldown takes more than two hours. To align optics in the Spectrum tab meanwhile,
Instruments shows a checkable button **Allow warm acquisition** next to **Read
temperature**. It appears only for the local InGaAs backend under
`locked_at_setpoint`, and is disabled during a measurement or while switching.

- **Allows:** the Spectrum tab's own Acquire 1D, Run 1D and preview, which then run
  although the detector is not at target. The readback is still taken and saved;
  a recent warm reading is reused for the same 20 s window as a passing one.
- **Never allows:** scans or other unattended runs (Dual Gate, MegaSweep, ...).
  A scan point on a warm detector is refused exactly as before with `Detector is
  not cold: ...`. Only the `monitor_only` config policy relaxes scans.
- **Resets:** off at every connection (so after a reconnect or app restart). It also
  switches itself off, and the button unchecks, at the first readback that
  satisfies the rule above; if the detector later warms up, acquisition is refused
  again. You can also uncheck it yourself.
- **Shows:** the acquisition line reads `Acquisition: ... · manual acquisition
  allowed while warm; scans still require the detector at setpoint`. The
  temperature label keeps its amber tone.
- **Frames:** a frame taken under it keeps `policy: locked_at_setpoint` and
  `verified: false`, and `temperature_verification.manual_override` is `true`.
  Every other frame on a gated runtime has `manual_override: false`. Do not use
  marked frames as cold data.

### What each frame records (v10)

The acquisition metadata of a frame carries `temperature_verification` and
`session_fault_retries`. On a gated runtime `temperature_verification` holds:

| Field | Meaning |
| --- | --- |
| `verified` | `true` if the readback used satisfied the rule above, else `false` |
| `policy` | `locked_at_setpoint` or `monitor_only` |
| `cooling_controlled` | always `false`: the app writes a target but does not regulate |
| `setpoint_programmed`, `setpoint_c` | `true` and the value the session wrote (−100.0) |
| `state` | `locked`, `unlocked` or `range_endpoint` |
| `controller_estimate_c` | sampled value in °C, `null` when none was supplied |
| `status_before`, `status_after` | controller status words (register 0x42) around the sampling |
| `readback_utc`, `readback_age_s` | time of the reading and its age when the frame was saved |
| `readback_request_id` | request ID of that reading |
| `manual_override` | `true` only for a Spectrum acquisition taken under **Allow warm acquisition** while the reading was not satisfied; otherwise `false` |
| `absolute_accuracy_verified` | always `false` |

Without a gate (v7–v9, or a frame with no reading) the record is `verified: false`,
`policy: experimental_unverified`, `cooling_controlled: false`. The native metadata
of a frame that took its own reading also holds `temperature_readback`, the full
validated receipt with its raw words; frames that reused a reading do not. The
native field `temperature_verified` stays `false`.

"Verified" means only that the controller's own report was consistent with the
programmed target when the reading was taken, up to 20 s before the exposure
started. It does not mean the detector temperature was measured independently or
calibrated, that it stayed there during the exposure, or that the target was read
back from the controller. `session_fault_retries` is 0 for a normal frame and
counts the repeats described next.

### Recovery from a lost frame

A transient transport fault during a frame costs a short pause and a repeat of
the point. It does not need a manual disconnect and reconnect. The app log shows,
for example:

```
Local WinUSB frame lost; repeat 1 of 3 in 1 s: Native session stopped with transport error 13 after 227 frame(s); this frame was lost and the detector was released cleanly. The next acquisition starts a new session.
```

The repeat starts a new native session (reinitialization; v10 writes the setpoint
again and the temperature gate reads afresh) and takes the whole request again,
including every accumulated subframe. The pauses before repeats 1, 2 and 3 are 1,
5 and 15 s (`SESSION_FAULT_BACKOFF_S`). **Stop** or a scan stop cancels during a
pause, within about 50 ms. The saved frame records how many repeats it needed in
`session_fault_retries`.

The bridge renews the session only when all of these hold: a frame had been
requested and was awaiting its receipt; the helper then ended the session itself
with a positive native error other than 995 (cancellation); its cleanup proof is
valid and the detector claim is released; and fewer than four such faults have
occurred in a row without a delivered frame in between (a delivered frame resets
the count). Otherwise the fault stays latched and the app reports it as before:
reconnect explicitly. That covers evidence that does not add up, an unproven
release (ownership retained), and the fourth consecutive fault. The retries are
bounded so that a detector that keeps faulting is reported rather than hidden
behind a scan that never advances.

First observed case: on 2026-12-03 at 22:35 local time, a 10 ms preview session
delivered 227 frames and then stopped itself with native error 13 at the start of
frame 228. The cause is not established. The recovery is covered by offline tests
with a fake bridge; it has not been exercised on the instrument.

### Detector warming notice (v10)

If a cold detector starts to warm, the PC's ntfy subscription receives a notice
titled **InGaAs detector WARMING**:

```
InGaAs detector left its cooling target: unlocked at -62.0 C (target -100.0 C). Acquisition is refused until it is cold again. Check the liquid nitrogen.
```

With `monitor_only` the second sentence reads "Acquisition continues
(monitor_only)." A later cold readback sends **InGaAs detector cold again**
(`InGaAs detector is cold again: locked at -100.0 C (target -100.0 C).`).

A notice is sent only after this connection has seen the detector cold at least
once (a readback that satisfies the gate rule), and only after two consecutive
readbacks that do not. Cooling down after connecting therefore raises nothing, and
one odd sample does not page anyone. Readbacks come from idle polling and from the
pre-exposure check, so no new reading, and no notice, arises during a long
exposure. The state starts over at each connection; an app restarted on a warm
detector stays silent until it has seen it cold. The notice is also written to the
app log.

It uses the PC's existing ntfy subscription (the app's `notify_warning` sender), so
Settings > Notifications > PC Notifications must be saved on this PC; see
[Per-PC ntfy subscriptions](usage-reference.md#per-pc-ntfy-subscriptions). Sending
is best effort: with no subscription saved, no network, or the app closed, nothing
arrives.

### Locked-state sampling

The original driver stops at a locked first status and echoes its cached target,
so a locked controller supplies no sampled value. The v10 runtime samples the ADC
there as well (the same eleven queries, conversion and half-degree rounding as an
unlocked reading), in `legacy.c` and `helper.c` under `WS_SETPOINT_PROTOCOL`, and
the Python receipt validator accepts that receipt. The label appends
`· reading X °C` to the locked text, and the gate compares that reading with the
target, so a Locked flag at a value outside ±2.0 °C is refused.

Status: built, covered by the offline fake-transport suite (locked first status
with eleven samples), and installed on this PC on 2026-12-03. A real locked
readback has **not** been observed yet: at the time of installation the detector
was still cooling (−74.0 °C, unlocked). Confirm the first locked reading against
the −100 °C target before relying on it.

### Label texts (v10)

The Instruments temperature label, from `ui/instrument_panel.py`. Readbacks older
than 15 s are not shown; the monitor line then reads `Waiting for an idle native
session and fresh controller readback`. Paused readings use a neutral color.

| Situation | Label (colour) | Detail line |
| --- | --- | --- |
| Unlocked with an estimate, target programmed | `InGaAs Unlocked · controller estimate -50.0 °C → -100.0 °C` (amber) | `Setpoint -100.0 °C written at session start` |
| Locked, target programmed | `InGaAs Locked at setpoint -100.0 °C` (green), plus ` · reading -99.5 °C` when a sampled value exists | `Setpoint -100.0 °C written at session start` |
| Lock flag, runtime does not program a target (v7–v9) | `InGaAs lock flag set · setpoint not programmed` (amber) | `This runtime does not write the cooling target; the lock may be near -25 °C (factory target X °C)` |
| Range endpoint | `InGaAs Unlocked · warm limit (≈ -25 °C or warmer)` or `InGaAs Unlocked · cold limit (≈ -152 °C or colder)` (amber) | |
| No fresh readback | `InGaAs temperature: unverified` (neutral) | `Cooling is not controlled by the local backend` |

Green means Locked with a programmed target. The label does not compare the reading
with the target; the exposure gate does. The monitor line reads `Automatic idle
refresh`, `Measurement in progress · Refresh paused` or, in red, `Controller
temperature read failed`.

The acquisition-condition line reads `Acquisition: <recipe> · <condition>`, where
the recipe is `manual exposure and accumulation`, `100 ms single frame` or `1D
acquisition`, and the condition is:

| Policy | Condition |
| --- | --- |
| `locked_at_setpoint`, label Locked at setpoint | `temperature satisfied; rechecked at each exposure` |
| `locked_at_setpoint`, otherwise | `requires Locked at setpoint; checked at each exposure` |
| `locked_at_setpoint`, otherwise, **Allow warm acquisition** checked | `manual acquisition allowed while warm; scans still require the detector at setpoint` |
| `monitor_only` | `temperature recorded, not enforced` |
| runtime without a setpoint | `temperature unverified` |

### Rebuilding v10

```powershell
python tools/winspec/build_persistent_winusb.py --portable --temperature --microsecond-exposure --temperature-setpoint --baseline-root <usb_compat> --output <fresh directory> --cc .runtime\build-tools\tcc\tcc.exe
```

`--temperature-setpoint` requires `--microsecond-exposure`, which in turn requires
`--portable --temperature`. The result is release
`experimental-persistent-portable-v10-setpoint` in `runtime-v10-setpoint`. The
build needs the Python package `pefile` in the environment that runs it. A copy of
the pinned `tcc` compiler is kept at `.runtime\build-tools\tcc\tcc.exe` on this PC;
`.runtime` is ignored by Git, so it exists only here. The offline integration
tests (`SPECTRALSWEEP_WINUSB_OFFLINE_RUNTIME`) cannot run while the app has the
InGaAs connected: the helper holds a single-instance mutex, so a second helper
exits at start. Disconnect the detector first.

### Installing and selecting a runtime

Install the verified private bundle and select it once while the controller is
idle. The GUI and the temperature command both follow that selection. The
temperature command closes its session after one read.

```powershell
.\.venv-pyside6-313\Scripts\python.exe -m tools.winspec.migrate_winusb install --version v7 --zip C:\Transfer\ST133-InGaAs-Win11-x64-v7-temperature.zip
.\.venv-pyside6-313\Scripts\python.exe -m tools.winspec.migrate_winusb use-runtime v7
.\.venv-pyside6-313\Scripts\python.exe -m tools.winspec.migrate_winusb temperature
```

The default acquisition backend remains XP WinSpec; selecting Local WinUSB is
explicit. Source changes do not update an already-running Python process.
Finish any active measurement before restarting the app to load this release.

## Cancellation and failures

Abort cancels publication of the current spectrum, including the entire pending
accumulation. No partial average is published, and unacknowledged subframes
remain protected. In v9 the bridge can signal cancellation during a long
integration. The helper confirms STOP, USB drain and worker completion
before releasing the device. In earlier releases the persistent helper completes
its own native STOP/drain and the bridge requests session close; Abort is not
an immediate hardware Stop. Reconnect explicitly after cancellation or failure.
The process is never killed. Acquisition is not retried automatically, with one
exception: a request whose frame was lost to a transport fault that the helper
reported and cleaned up after is repeated on a new session, with a short pause
and a bounded number of times (see Recovery from a lost frame).
On Windows, the reader opens published JSON receipts with read/delete sharing,
so an outstanding rename handle does not prevent reading the complete file.
It does not share write access, and rejects non-object or oversized (>16 KiB)
JSON receipts. If another lock makes a receipt temporarily unreadable with `PermissionError`, the
bridge waits for that same file under its original 30-second deadline and checks
for helper exit. It never resends START or extends the deadline. Invalid JSON
and other read errors fail immediately. Metadata records cumulative receipt-read
contention attempts for the session.

Native evidence is initially retained under
`.runtime/winusb-ingaas/sessions/` inside this checkout. Each session has a fresh
directory and each request has an immutable frame directory. Save-confirmed
retention (described below) can later remove eligible old temporary evidence. CSV metadata
includes those paths, payload/helper hashes, request/session IDs, sequence, PID,
cold-start status, timing and the temperature policy (unverified on releases
that do not program the setpoint; see What each frame records).
Per-frame cleanup is checked before publication; final session cleanup is
recorded only on close. Raw initialization/temperature evidence stays in the
native session files. Malformed, incomplete or cancelled frames are rejected.

Every request also records a UUID, bridge session and sequence, requested center
wavelength/settings, observed optics before capture, native process PID and
timestamps. The backend rejects a result with a different request ID or payload
hash. Responses are published atomically after their data files are complete. These
checks associate the software request with its returned bytes; they do **not**
prove that a complete frame came from the latest physical exposure. Metadata
therefore explicitly reports `hardware_frame_freshness_verified: false`.
Identical payloads are not automatically rejected: real dark or flat frames can
legitimately match. A controlled dark/bright alternation is still needed to test
physical frame freshness.

If the helper does not exit within 30 seconds, the application reports
unresolved ownership and retains the process. `active.json` prevents another
instance from starting a new capture. Inspect its output directory and
`process.json` to diagnose the retained owner. Explicitly connecting Local WinUSB
after a crash can archive a claim as `active-recovered-<session-id>.json` when the
recorded app and helper processes have both exited and the matching native
session has a valid, error-free `closed.json` cleanup receipt. The session's
capture files and retention state are preserved. Claims without a recorded host
PID and claims with live processes or uncertain cleanup require manual review.
Failed disconnect retains the connection object so cleanup can be retried.

## Validation scope

The persistent executable is a separately built release using the same fixed
native recipe as the October 13 XP/Win11 comparison. Its reusable frame/session
lifecycle and observer are separately tested. Original single-frame diagnostic
manifests and receipts remain unchanged.

Automated tests cover raw-data and lifecycle rejection, cancellation, owner
retention, recipe checks, point-by-point acquisition, backend selection, and
spectral export provenance. Controlled optical freshness through long scans,
temperature control, and hardware-triggered abort require native validation.

Validation on the tested computer, October 13, 2026:

- Relevant regression suite: 433 passed, 4 skipped.
- One live capture through the installed local bridge returned 512 uint16
  samples, including 113 zero values. Native/USB bytes and exported CSV values
  matched exactly. Cleanup and process exit were verified; no active owner
  receipt remained.
- Driver/configuration snapshots, PIXIS and existing measurement processes
  remained unchanged across that capture.
- The real frame was displayed and saved with SpectrumPanel. The normal
  controller Apply/Acquire flow was tested offline with an optics substitute;
  this smoke test did not command the live LightField optics or restart the
  existing measurement application.

Local evidence: `tmp/winspec-driver-rollback-20261013/app-integration-smoke/`.

## Per-frame latency

Before persistent sessions, the helper started and closed a full native camera
session for each frame. The app smoke took 2.03 seconds inside the helper: about 0.84 seconds
reading EEPROM, 0.56 seconds configuring/initializing, and 0.33 seconds from
Start to publication (including the 100 ms exposure). Those timings are measured
for this diagnostic lifecycle, not a limit on WinUSB throughput. An XP WinSpec
per-frame timing benchmark under matched settings has not yet been recorded.

The original app preflight launched PowerShell for each PnP query (about 2.1
seconds per call), at both Apply and Capture. It now queries current PnP metadata
directly with Windows Configuration Manager; it does not cache device presence,
open a camera handle or send camera commands. Each check requires the exact
controller instance, WinUSB service, a started devnode, and no problem/removal
flags. Driver/runtime checks and the native cleanup barriers remain enabled.
The implementation follows Microsoft's documented
[device lookup](https://learn.microsoft.com/en-us/windows/win32/api/cfgmgr32/nf-cfgmgr32-cm_locate_devnodew),
[service property](https://learn.microsoft.com/en-us/windows/win32/api/cfgmgr32/nf-cfgmgr32-cm_get_devnode_registry_propertyw), and
[status APIs](https://learn.microsoft.com/en-us/windows/win32/api/cfgmgr32/nf-cfgmgr32-cm_get_devnode_status).

After this change, six additional serial 100 ms hardware captures passed:

- PnP query median: **0.384 ms** over 20 read-only calls.
- Apply-equivalent preflight plus complete bridge capture: **2.383–2.804 s**,
  median **2.485 s**. This excludes physical LightField preparation and GUI
  updates; the older approximately 6.4 s figure was a component-based estimate,
  not a measured before/after GUI comparison.
- All six requests, output directories and payload hashes were distinct;
  native/USB bytes and cleanup evidence passed. No active owner remained.
- Protected drivers, configuration, PIXIS and existing measurement processes
  were unchanged. Illumination was uncontrolled and optics were not commanded,
  so this does not establish absence of a full stale physical frame.
- Updated relevant regression suite: **450 passed, 4 skipped**.

Evidence: `tmp/winspec-driver-rollback-20261013/latency-validation-01/`.

The persistent release now performs identity/configuration once per connection.
Offline validation includes multiple changing frames, consumer-unlock/rearm
races, short/stale/error/disconnected transfers, late native errors, atomic
receipt publication, EOF/truncated commands, cancellation and retained ownership.
This historical run did not establish physical exposure freshness or
long-duration preview throughput.

### Persistent-session measurement

Six explicit physical captures on October 13, 2026 (local time), all at 100 ms:

- First frame including initialization: **2.358 s**.
- Next five frames: **0.216–0.252 s**, median **0.224 s**.
- Compared with the previous separate-process median of 2.485 s, subsequent
  bridge captures took about **91% less time** (approximately 11.1 times faster).
  Both series include an Apply-equivalent bridge preflight and exclude physical
  LightField preparation and GUI updates. These are separate short series, not
  a matched XP benchmark or a continuous-acquisition throughput specification.
- All six frames used one helper PID; identity and configure each ran once;
  six START requests completed with distinct UUIDs and payload hashes. Each
  1024-byte native frame matched its observed USB transfer. Final close verified
  all six frames and error zero; the helper exited and released the owner claim.
- Zero counts remained 114, 112, 113, 113, 114, 112. Persistent initialization
  addresses latency; it does not resolve the previously observed zero pixels.
- Protected drivers, configuration, PIXIS and running measurement processes
  remained unchanged. No physical LightField optics commands were issued.
- Relevant WinUSB/WinSpec/LightField/controller/UI regression suite:
  **555 passed, 4 skipped**, including the actual helper with fake transport.

The historical p007/v2 helper SHA-256 is
`4481a67074808fb11576ae95e784ac7565cdfa9102290727782f9a90c482f3dd`;
its offline build evidence SHA-256 is
`dd69ed1bfc3889066e91bee0ff30e7bce907c45dc2896df9496ca0ae7d831ef9`.
Build evidence: `tmp/persistent-builds/p007/evidence.json`.
Hardware evidence:
`tmp/winspec-driver-rollback-20261013/persistent-validation-01/`.
Restart SpectralSweep after the current measurement finishes to load the code;
the already-running application was not restarted during this validation.

### Optical validation preparation

`tools/winspec/validate_local_optical.py` adds a diagnostic around the unchanged
persistent bridge. It keeps the same session across explicitly confirmed dark
and light batches, saves every frame including the first after each transition,
and stops on the first timing, identity, clipping or optical-state failure.
The initial reference needs 20 dark and 20 light frames. Its predefined statistic
is the mean across all 512 pixels, including zero pixels. Light-minus-dark must
exceed both 5 mean ADU and five times the larger within-state standard deviation;
no full-scale samples are accepted. A failed separation gate is inconclusive
about old frames, not proof of a driver fault. Later frames are compared with
these frozen references; signal drift can also cause rejection.

The native timing gate uses request-scoped `start_call_before` and
`publication_observed` log events, with a 95 ms diagnostic minimum for the fixed
100 ms recipe. It does not pad early results, measure the physical exposure gate,
or prove freshness. Labels record the operator's reported illumination rather
than an independently measured shutter state. Temperature remains unverified.
Repeated nonperiodic light changes and return-to-dark checks are required before
drawing optical conclusions. The private lab runner caps a session at 160 frames,
accepts at most 20 per explicit command, and closes normally after ten idle
minutes. No camera is opened by importing the diagnostic or running its tests.

Preparation checks: 18 focused tests passed, one optional native-fake integration
test skipped. Read-only protected-state/runtime/device preflight passed. Physical
optical capture was not started. The operator cannot block the light and
requested direct testing, so the unchanged-illumination stability diagnostic
below is used instead. Evidence: `tmp/winspec-driver-rollback-20261013/optical-preflight-01.json`.

### Extended stability validation and fixes

The original p007 event registry counted every event ever created toward a
32-slot limit, even after events were closed. A long fake-transport test
reproduced failure on request 14 (13 completed frames), with verified cleanup.
The separately built p008/v3 release reuses freed slots while retaining a limit
of 32 live events, preserves tracking on failed close, and requires both zero
live events and balanced lifetime counts at destruction. The frozen source
tree is unchanged; the builder makes a hash-checked private source copy.

Native offline checks passed 1,000 frames with one initialization, 2,006 events
closed, and identical initial/final handle counts (238). A separate real-Windows
event test checked the live limit, failed-close retention, slot reuse and 2,033
balanced event creations/closes. The p008 helper SHA-256 is
`7f6f969139bcade8244ebdad6e452dbe9f494de4cdb62ec9fe42ff7c16cd62bd`;
build evidence SHA-256 is
`0ce6d0b94fb09696c619b1597aa8569d0a45a45a3e923901f4071d9bd657ce53`.
Build evidence: `tmp/persistent-builds/p008/evidence.json`.

The first physical stability attempt stopped after 23 accepted frames because
Python received `PermissionError` when opening frame 24's receipt. Native frame
24 was complete: 1,024 bytes matched the USB transfer, its request identifiers
matched, and its START-to-publication duration was 107.624 ms. Normal close
reported 24 completed frames and error zero; protected snapshots were unchanged.
Evidence: `tmp/winspec-driver-rollback-20261013/stability-validation-01/`.

A real Windows DELETE-access file handle reproduced the same Python errno 13
when reading an existing JSON file. Windows requires compatible sharing modes
until the conflicting handle closes, including sharing delete access for rename
handles ([Microsoft CreateFileW documentation](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)).
This supports a transient sharing-conflict explanation; the actual handle holder
in the physical failure was not identified. The original traceback was observed
in runner output; its saved result contains only the wrapper error. The updated
runner saves full failure tracebacks. Regression tests verify recovery after
releasing a real file lock, bounded failure with a persistent lock, and immediate
rejection of malformed JSON. Receipt waiting does not resend acquisition or
change the fixed recipe; it can add host-side delay before the next request.

`tools/winspec/validate_local_stability.py` saves every frame, checks native
identity, byte equality, request order, cleanup and request-scoped timing, and
stops on the first failure. The lab runner checks 100 frames before continuing
to a total of 1,000 in the same session, with mixed delays and first-frame checks
after 5- and 30-second idle periods. Resource counters and protected-state
snapshots are recorded. Illumination is unchanged/uncontrolled; physical frame
freshness, physical exposure duration and temperature remain unverified.

The second physical run on October 13, 2026 (local time) completed all **1,000
frames** in one session, with identity/configuration each performed once:

- All 1,000 request UUIDs and payload hashes were distinct. Each 1,024-byte
  frame matched its USB transport and separately saved diagnostic copy. No
  incomplete, full-scale, all-zero or mismatched-request frame was accepted.
- First bridge capture: **2.501 s**. Subsequent captures: median **0.272 s**,
  95th percentile **0.318 s**, range **0.199–1.075 s**. These exclude GUI and
  live LightField preparation. Occasional latency spikes remain; for example,
  frame 423 spent 697.769 ms inside the native START call. The cause of those
  longer calls was not established.
- START-call entry to publication: median **108.8075 ms**, minimum **104.982 ms**,
  maximum **792.295 ms**. No request violated the predefined 95 ms minimum.
  This interval includes native-call overhead and does not directly measure the
  physical exposure. START-call-return to publication can be shorter than
  100 ms, because exposure may already have begun inside the call.
- The first frames after 5 s and 30 s planned idle periods had mean signals
  within **+0.048%** and **-0.070%** of their neighboring-frame medians. Their
  START-to-publication intervals were 110.202 ms and 149.241 ms. This is an
  unchanged-illumination comparison, not an optical freshness test.
- Six receipt-read contention attempts occurred across six frames and recovered
  by reading the same file. There were exactly 1,000 native START requests;
  none of these reads caused an additional capture.
- Sampled helper handle count stayed **267** from frame 20 through frame 1,000.
  Private memory increased by 110,592 bytes (108 KiB) between those samples;
  thread counts were 1–4. Final destruction closed **2,006 events**, reported
  1,000 completed frames/error zero, and the process exited normally. The owner
  claim was released. This bounded series does not establish indefinite uptime.
- Every frame still contained **110–116 zero pixels**. The test does not explain
  their cause or certify temperature. No optics, cooling or driver changes were
  made; protected drivers/configuration/PIXIS/measurement snapshots matched.
- Final relevant regression suite: **573 passed, 4 skipped**, with the p008
  offline native helper enabled. The real Windows receipt-lock regression and
  independent saved-evidence revalidation passed.

Evidence: `tmp/winspec-driver-rollback-20261013/stability-validation-02/`, including
`result.json`, `saved-evidence-analysis.json`, every raw frame and protected
snapshots. Native evidence:
`.runtime/winusb-ingaas/sessions/20261014T030332-91ab0f45/native/`.
The previously running SpectralSweep application was not restarted; load these
changes after its current measurement has finished. Passing this series supports
bounded software/transport stability. It does not rule out a complete old
physical frame with valid bytes, certify the exposure gate, or replace optical
and temperature validation before broader measurement modes are enabled.

### Receipt handoff revision

The Python receipt reader now explicitly uses `CreateFileW` with
`GENERIC_READ`, `FILE_SHARE_READ | FILE_SHARE_DELETE`, and `OPEN_EXISTING`.
The native writer already finishes, flushes and closes the temporary file
before atomic rename. Sharing delete access lets a reader open that fully
written file while a rename handle is still held. Write sharing is omitted so
an outstanding writer must close before the receipt is accepted. This follows
the Windows sharing contract linked above; the holder of the original physical
run's temporary lock remains unidentified.

This change covers ready, frame and close receipts through the common reader.
The bounded wait remains for other transient locks, with the same original
deadline and no acquisition retry. Only a UTF-8 JSON object of at most 16 KiB
is accepted; request/session/sequence, frame bytes and native cleanup validation
are unchanged. Native p008/v3 binaries and their acquisition recipe are unchanged.

The reader transfers each Windows handle to a CRT descriptor, then keeps that
descriptor explicitly owned while using a Python stream with `closefd=False`.
A context-manager `finally` closes it once. Review found and regression tests
reproduced the alternative's double-close risk when stream construction had
already consumed a descriptor before raising. Ownership now follows the
[CRT handle-transfer contract](https://learn.microsoft.com/en-us/cpp/c-runtime-library/reference/open-osfhandle).

Offline tests use a real DELETE-access handle held across an actual file rename:
ordinary `Path.read_text` fails, while the new bridge reads the same receipt
without waiting or retrying. Other tests cover a still-open writer, exclusive
locks released later or held through the timeout, invalid JSON/size/shape,
1,000 reads without handle growth, and failures at both ownership-transfer
boundaries. The file lock tests do not open or command a camera.

Physical revalidation with the new reader completed another **1,000 frames**
at fixed 100 ms with unchanged illumination, one native session, and the same
mixed-idle schedule. This run recorded **zero receipt-read contention attempts**
(the preceding run with the waiting-only reader recorded six). All 1,000 raw
frames, USB snapshots, saved copies, request identifiers and receipts passed
independent revalidation. No acquisition was retried. The two runs are separate
series, not proof that every possible permission error has been eliminated.

First bridge capture was 2.486 s; subsequent captures had median **0.272 s**,
95th percentile **0.318 s**, and range **0.202–0.692 s**. Native START entry to
publication ranged 105.807–502.947 ms. First-frame checks after 5 s and 30 s idle
passed. Helper handle samples stayed at 267; Python-reader spot checks after
frames 425 and 900 both showed 167 handles. Normal close reported 1,000 frames,
error zero and 2,006 closed events. The owner claim and processes were released,
and protected-state snapshots matched. Zero pixels remained 110–117 per frame;
temperature, physical exposure duration and physical frame freshness remain
unverified.

Evidence: `tmp/winspec-driver-rollback-20261013/stability-validation-03/`.
Native session: `.runtime/winusb-ingaas/sessions/20261014T033439-e5f4186c/native/`.
The runner's implementation pins include `app/devices/winusb_evidence.py`.
Final relevant regression suite: **584 passed, 4 skipped**, including native
fake transport and 14 receipt-reader tests. One earlier broad run hit the
unchanged LightField 20 ms frozen-setting test's timing-sensitive error-message
assertion; its isolated 16-test file and the full final rerun passed. No
LightField source or test was changed to obtain that result.

The requested broader exposure, accumulation, stop/reconnect and temperature
qualification remains a separate capability stage. This receipt-handoff change
does not enable those modes or remove the fixed-100-ms restriction.

### Save-confirmed cache retention (2026-10-14)

`app/devices/winusb_retention.py` adds retention to the existing persistent
bridge and SpectrumPanel save path. It does not change the native executable,
driver, exposure recipe, frame validation or acquisition retry policy.

After CSV and completed experiment metadata are saved, the panel acknowledges
the **frozen acquisition snapshot**, not the controller's current frame. The
acknowledgement verifies the exported file hash, completed/non-degraded metadata,
session/request/sequence and the SHA-256 reconstructed from all 512 saved raw
uint16 counts. It flushes the output files before committing an acknowledgement
to `.runtime/winusb-ingaas/retention.sqlite3`. Saving an experiment inside the
temporary cache cannot authorize cleanup. Missing or failed acknowledgement
keeps the native files and logs a warning; it does not retry acquisition.

Cleanup runs on the acquisition worker between explicit requests (under its
existing acquisition lock), and after verified normal native close. A save
after disconnect is acknowledged immediately and becomes eligible on a later
capture/close cleanup pass. The saver itself does not delete files. Each pass
processes at most 32 frame candidates and 32 session candidates; locked or changed
items are skipped and the cursor moves on. Cleanup rechecks exported hashes,
raw counts and the remaining native file identities before removing only the
five known files for that frame. It never recursively deletes a frame directory
or follows a symlink/junction.

The cache reads its local policy before each exposure and when checking a Dual
Gate plan. A policy edit takes effect on the existing detector connection. The
native helper receives its log rotation size when it starts.

| Setting | Default | Meaning |
| --- | ---: | --- |
| `keep_frames` | 1000 | Protect the newest 1000 indexed frames, including unsaved/failed frames |
| `max_frames` | 10000 | Admission threshold for all persistent and historical cached frame directories |
| `max_files` | 60000 | Admission threshold for cached files |
| `max_bytes` | 1073741824 | 1 GiB estimated cache allocation, rounding small files up to 4 KiB |
| `min_free_bytes` | 536870912 | Keep at least 512 MiB disk headroom |
| `batch_size` | 32 | Maximum frame/log-segment/session candidates in each cleanup category |
| `keep_sessions` | 10 | Keep headers, initialization log and final log of the newest 10 successful closed sessions |
| `max_session_log_bytes` | 67108864 | v4: rotate the log at the next frame boundary after 64 MiB; legacy helpers: admission limit |

Override individual settings in
`.runtime/winusb-ingaas/retention-policy.json`, for example:

```json
{"keep_frames": 1000, "max_frames": 10000, "max_bytes": 1073741824}
```

Policy values must be positive integers (`min_free_bytes` may be zero), and
`keep_frames` must be smaller than `max_frames`. No policy override file is
created by default. Thresholds are checked **before** sending the next native
request, with an additional 1 MiB/16-file reserve. A just-completed frame can
temporarily bring the recent-frame window to 1001 until the next cleanup pass.
An invalid policy/index, incomplete inventory, insufficient space or exceeded
threshold prevents a new request. Capacity pressure leaves the existing helper
idle and normally closable; it does not kill/restart it or resend a capture.

Before a Dual Gate run changes hardware settings, it counts the raw Local
WinUSB exposures in the applied plan, including repetitions and accumulations.
It rejects plans that exceed the frame limit even after allowing for potentially
reclaimable saved frames. File count, disk space and the validity of saved
exports are still checked during acquisition.

The active native log is never truncated or renamed. The v4 runtime rotates it
between complete frame requests, as described below. Older successful closed
session headers/logs are removed only after every indexed frame has been safely
reclaimed, close proof is valid, no unexpected files remain, and the recent-session
window allows it. Legacy helpers without the log protocol still stop admitting
requests at their session-log limit; they require an explicit normal reconnection.

Unsaved, incomplete, failed and ownership-unresolved sessions remain protected.
Their retained contents can exhaust the global budget; new acquisition then
stops rather than evicting scientific data. Historical runs predating this
index, including the original `captures/` directory, count toward capacity but
are never adopted for deletion. Existing physical validation evidence is kept.
Both full inventory and directory-read failures fail closed; partial counts are
never reused on retry. Inventory runs once per cache owner and is maintained
incrementally; a pressure-triggered rescan recognizes evidence the user has
archived while idle. Installed runtime binaries and permanent experiment output
are outside the cleanup scope.

Validation uses temporary directories and fake transport only. A real p008
native executable in `--offline-session` mode completed 60 consecutive explicit
requests while each result was exported and acknowledged. With test settings
`keep_frames=5`, `max_frames=20`, cache stayed at most 6 frames and ended at 5,
using one initialized process with sequences 1–60 and normal close proof. Tests
also cover actual SpectrumPanel saves, failed metadata writes, restart recovery,
changed exports/native files, Windows junctions, locked-file retries, failed and
unfinished frames, stale counts after archival, historical usage, each capacity
gate and a corrupt index that blocks capture while permitting orderly close.
This cache revision has not yet been exercised on the physical camera. The
earlier 1000-frame physical runs tested the preceding receipt-reader revision.

Final verification for this revision: **57 targeted tests passed**, including the
60-frame native fake-transport run and a real Windows junction test. The broader
WinUSB/WinSpec/LightField/controller/spectrum/experiment regression selection
completed **677 passed, 4 skipped** in 92.60 seconds. The pinned installed v3
runtime hashes and the original comparison/UI patch preservation check passed.
The running measurement processes were not restarted, and no retention index or
cleanup was created in the real camera cache during validation.

### Persistent native log rotation (v4, 2026-10-14)

The v4 helper keeps the camera connection and controller initialization while
rotating the native log. Before the next explicit capture request, after the
previous frame's STOP/drain/worker-join checks, it creates the next numbered log,
flushes and closes the previous file, publishes its immutable sealed receipt,
then atomically replaces `log-state.json`. A native writer lock covers both
writes and rotation. No camera reconnect, reset, automatic capture retry or
additional initialization is part of rotation. File flushing can add a small
delay between frames; the threshold is soft because an entire frame remains in
one segment. The configured threshold must be 4 KiB through 512 MiB.

`ready.json` advertises `log_protocol: 1` and the configured threshold. Each
`frame.json` identifies its `log_segment`; a seal records session identity,
segment number, completed frame range, final byte size and error state. The
Python bridge validates the handshake before sending any capture, and links
each validated frame to the current indexed segment. Optical and stability
diagnostics follow that segment instead of always reading `session.jsonl`.

Cleanup only reclaims a sealed middle segment after **every dependent frame**
has been exported, acknowledged and reclaimed outside the recent-frame window.
It verifies indexed hashes before unlinking the two known log/seal files. The
initialization segment, active/final segment, recent or unsaved frames, failed
sessions and incomplete evidence remain protected. Interrupted log/seal deletion
can resume after rebuilding the cache owner. The old per-record stdout mirror
is removed, so `stdout.txt` cannot silently duplicate the growing acquisition log.

Failure to create, flush, seal or publish a log segment stops admission before
the next exposure. A logging fault immediately before START is checked again
before issuing START. Normal cleanup is attempted, evidence is retained, and
there is no retry. Actual disk exhaustion, unsaved data filling the global cache,
invalid evidence or the existing 999999-request limit still stop acquisition;
rotation only removes the former single-log-size pause.

The update requires a new application process to load the Python changes.
Apply it by normally closing and reopening SpectralSweep after the current
measurement finishes. Existing measurement processes are not restarted by the
installation, and the v3 runtime remains available alongside v4.

Verification for this revision:

- `tmp/persistent-builds/p010/evidence.json`: native build, 1000 sequential fake
  transport frames, EOF/partial-command/ready failure tests and modes
  13/16/18/19/20/21/22/23/24 passed. Physical helper was compiled, never executed.
- Eight dedicated rotation tests passed: 80 frames across at least 20 log
  segments, one initialization, complete frame/segment association, balanced
  process handles and bounded stdout; 36 bridge captures with real exports and
  bounded cache; injected pre-START log failure; blocked next-log, seal and state
  publication all produced no extra START and preserved prior frame bytes.
- Broader application regression: **699 passed, 4 skipped**, 126.48 s, exit 0.
  This includes invalid handshakes, unsaved/failed evidence protection, segment
  deletion/restart recovery and normal closed-session reclamation.
- Independent review has no remaining actionable findings. Installed v4 pins
  verify, v3 remains present, original comparison/UI patch reverse-check passes.
  Existing measurement PIDs 24376/54284 retain their original start times.
  No real native ownership claim or retention index was created.

The physical helper SHA-256 is
`8ee9866579e6e90c2b1bd22d93ada9dd9e1a76dfe13b699fdb653a26641bb86e`;
the build evidence SHA-256 is
`293b8cf544ea8c5155ab9d39c1803e4a825f36fb2a8d01523439eefd9951f592`.
The installed manifest pins both. These are offline results, not a physical
camera endurance qualification. Exposure remains fixed at 100 ms, one exposure
per request; cooling, temperature and hardware frame freshness remain unverified.

### Physical v4 rotation and save-retention test (2026-10-14)

The installed v4 helper completed **1000 physical A010/ST133 frames** in one
connected session. The test used the production bridge and experiment save/
acknowledgement functions, fixed 100 ms exposure, unchanged/uncontrolled light,
and no temperature or optics writes. It did not operate the existing GUI or an
automated wavelength scan. Runtime policy overrides were confined to this test
process: a 16 KiB rotation threshold and a 50-frame recent window, so rotation
and reclamation occurred repeatedly. The configured application defaults remain
64 MiB and 1000 recent frames.

Before physical acquisition, an offline rehearsal exposed an eligible-frame
starvation bug: a frame saved after the cleanup cursor had passed it could wait
indefinitely while newer saved frames kept arriving. Cleanup now freezes an
upper ID for each sweep round, including log and session sweeps. New arrivals
cannot keep an old round open. Regression tests cover continuous arrivals,
late saves with batch sizes 1/4, and formerly locked log segments. **71 scoped
tests passed, 2 native tests skipped**; independent review found no outstanding
issue. A 120-frame fake-transport rehearsal then verified delayed save and
cleanup across 21 segments. Its initial final-check failure was a test assertion
expecting absolute paths in portable export metadata; corrected read-only
revalidation is recorded separately, preserving the original test result.
The native v4 binary and its pinned build evidence were unchanged.

Physical evidence: `tmp/v4-rotation-physical-01/result.json`,
`post-analysis.json`, `protected-before.json`, `protected-after.json`, and
the per-frame exports/receipts/raw copies and archived sealed logs beneath that
directory. The active session was
`.runtime/winusb-ingaas/sessions/20261014T050538-0f6ad6c4`.

| Check | Observed result |
| --- | --- |
| Frames / elapsed time including export, checks and planned waits | 1000 / 1631.56 s (27.19 min) |
| Native identity / configuration / destruction stages | 1 / 1 / 1 |
| Sequence, request IDs and payload hashes | Sequences 1–1000; 1000 unique IDs and hashes; no exact duplicate payload |
| Completed exports and saved evidence verification | 1000; all verified |
| Receipt read contentions / native close error | 0 / 0 |
| Sealed log segments | 169, segments 0–168; contiguous request coverage verified |
| Live cache peak / after normal close | 52 frames / 50 frames |
| Live log peak / after normal close | 12 log segments / 10 segments |
| Delayed save | Frame 11 protected through frame 100, then exported, acknowledged and reclaimed during continuing acquisition |
| Helper handles in 11 samples | 267 throughout |
| Sampled native private memory | 8945664–9273344 bytes; no sustained growth |
| Protected drivers, configuration and pre-existing measurement processes | Unchanged; test helper exited normally and owner claim was released |

The retained test exports and archived log copies are deliberately outside the
temporary cache, so cache deletion does not remove the validation evidence.
The session's maximum sampled logical file size was 469266 bytes, which is not
a measurement of filesystem allocation.

Warm bridge calls had median **0.714 s**, p95 **0.943 s**, maximum **2.167 s**.
Calls without rotation had median 0.702 s; calls with rotation had median
**0.866 s**. This confirms that rotation retains the connection but has measurable
work between frames; it does not establish constant frame cadence. Native START
to publication had median **108.876 ms**, p95 121.767 ms, and maximum 545.523 ms.
These are software observation intervals, not calibrated physical exposure
durations. The earlier v3 median 0.272 s was measured without this per-frame
save/reclaim stress workload and cannot isolate a rotation performance change.

After 5 s and 30 s planned idle periods, first-frame checks passed, with native
START-to-publication intervals of 109.118 and 110.076 ms. Their mean signals were
0.99938 and 0.99854 of neighboring-frame medians, respectively.

Zero readings remain: each frame contained **107–116 zero-valued pixels**, and
**107 pixel positions were zero in all 1000 frames**. No all-zero frame or
full-scale sample was seen. This run does not establish the cause of those
zeros, validate temperature/cooling, or independently prove optical frame
freshness under controlled illumination. The evidence supports the bounded
transport, receipt, rotation and retention checks; it is not a day-scale
endurance or general exposure/accumulation qualification.

### Offline pixel analysis of the v4 physical run (2026-10-14)

`tmp/analyze_v4_saved_pixels.py` re-read all 1000 preserved raw frames without
operating the camera. Each 1024-byte payload was checked against its saved
SHA-256, sequence, session, native receipt and recorded statistics before
decoding as 512 little-endian unsigned 16-bit samples. The recomputed per-pixel
zero frequencies also match the earlier post-analysis. All pixel numbers below
are **1-based**. No background subtraction, interpolation or zero replacement
was applied.

| Pixel analysis | Result |
| --- | --- |
| Zero in all 1000 frames | 107 / 512 pixels (20.90%) |
| Sometimes zero | 11 pixels |
| Never zero in this run | 394 pixels |
| Longest consecutive always-zero group | 2 pixels; positions are dispersed across the array |
| Always-zero counts in successive 64-pixel blocks | 13, 17, 11, 9, 14, 15, 12, 16 |
| Mean across first / last 100 frames | 2758.138 / 2815.953 counts, a 2.096% increase |
| Entirely zero frames / full-scale samples | 0 / 0 |

The intermittent positions are 35, 70, 148, 198, 205, 358, 361, 390, 447, 464
and 506. Temporal standard deviations include drift and changes in uncontrolled
illumination; they are not isolated detector read-noise estimates. The cause
of the slow mean change is not established.

The three valid historical XP frames (`xp-002` through `xp-004` in
`tmp/winspec-driver-rollback-20261013`) and three prior Win11 frames were
revalidated with their existing read-only evidence parsers, including original
SPE hashes, headers and acquisition-completion records. The failed/cancelled
XP overrun frame `xp-001` remains excluded. **All 107 always-zero v4 positions
were also zero in all three valid XP frames and all three prior Win11 frames.**
XP has 111 positions zero in all its three frames; its four additional positions
(70, 198, 447 and 464) are intermittent in the longer v4 run, zero in 943, 883,
160 and 937 of the 1000 frames respectively. Different sample counts and
conditions prevent interpreting this as recovery of four pixels.

The XP/v4 mean-spectrum Pearson correlation is 0.999938 across all pixels,
and 0.999907 after excluding positions always zero in either set. The overall
mean ratio is 1.001440. These describe similar saved patterns, not photometric
equivalence: gain/shutter differences remain, acquisitions were about six hours
apart, illumination was unmeasured and physical temperature was not verified.

For eligible adjacent frames (excluding the cold-start pair and planned-idle
pairs), mean-count changes had median +0.076 counts across 149 rotation
boundaries and -0.004 counts across 746 non-rotation boundaries. Median change
in zero count was 0 in both groups; their 5th/95th percentiles were -2/+2.
This descriptive comparison does not establish a causal absence of rotation
effects, but the fixed-zero pattern demonstrably predates v4.

Outputs are preserved in `tmp/v4-rotation-physical-01/pixel-analysis/`:
`summary.json`, `pixels.json` (all 512 pixel statistics), `frames.json`,
`source-hashes.json`, `pixel-overview.png` and `xp-comparison.png`.
The evidence does not support attributing the 107 fixed zeros to new v4 receipt
handoff or log rotation. It does not identify temperature, controller settings
or detector damage as their cause, nor establish that the pixels are dead.
Further diagnosis needs verified temperature and matched acquisition settings;
existing unvalidated temperature readings must not be treated as physical
temperature measurements.

### Variable recipes and measured latency (v5, 2026-10-14)

Installed release: `experimental-persistent-recipes-v5`, built in
`tmp/persistent-builds/p011`. Helper SHA-256:
`3f263c636b5ef604eb8372d9592fd98675ff6262881b6413794e7ee7c8e7445c`.
Build evidence SHA-256:
`df2203b888fb76259a917c5406744ceeb018ca3bebc131409e86bc67d76696a0`.
The frozen vendor sources and the v4 installation were retained.

The bridge negotiates recipe protocol 1. Exposure changes require verified
normal cleanup before another session may start. A nonzero close error leaves
the bridge faulted even when cleanup succeeded; it cannot become an implicit
retry. Each accumulated subframe retains its request UUID, consecutive sequence,
session, exposure, raw counts, payload hash and native receipt. A completed
export must match the entire frozen portable acquisition evidence and every raw
subframe before one transaction acknowledges all members for later cleanup.
Changed, missing or partially saved evidence authorizes no member.

`tmp/validate_winusb_recipes_live.py` exercised the production setup acquisition,
accumulation, bridge and export code with an explicitly unverified no-op optics
facade. It sent no LightField, routing, cooling or temperature commands. This is
detector validation, not an optical-routing or end-to-end scan qualification.
Evidence is in `tmp/v5-recipes-physical-01/`: 45 CSV/metadata pairs, `frames.json`,
`result.json`, complete `native-archive/`, the executed harness, protected-state
snapshots and independent `post-analysis.json`.

- **75 physical raw frames**, 75 distinct request IDs and payload hashes;
  73 frames formed **45 complete exported spectra**. Every exported CSV mean,
  constituent hash and archived receipt was independently rechecked.
- Five exposures, six frames per group, plus a return to 100 ms; all seven
  sessions passed exposure readback before/after initialization and normal close.
- At 100 ms, accumulation counts **2, 5 and 10**, two spectra each, passed exact
  sum/mean and constituent correspondence checks. Single-frame behavior also
  passed. These are sequential host accumulations, not native on-camera summation.
- Cancellation during the second pending frame of a requested five-frame batch
  produced no spectrum and no third request. Both raw frames remained, with no
  save acknowledgement. The helper drained and closed normally. An explicit
  new bridge then acquired and exported three frames successfully.
- Protected driver/configuration/process snapshots matched. The existing
  measurement processes were not restarted. Temperature and controlled optical
  frame freshness remain unverified; automated scans remain disabled.

| Exposure | Warm native START → publication median | Signal mean median | Full-scale pixels per frame |
| --- | ---: | ---: | ---: |
| 10 ms | 15.055 ms | 213.923 | 0 |
| 50 ms | 61.933 ms | 1454.970 | 0 |
| 100 ms, first group | 107.927 ms | 3001.888 | 0 |
| 300 ms | 312.930 ms | 8858.816 | 0 |
| 1000 ms | 1016.458 ms | 24102.109 | 14–16 |
| 100 ms, return group | 109.130 ms | 2998.148 | 0 |

Native intervals are software observations, not calibrated physical exposure
durations. The return-to-100-ms signal changed by −0.125%. Longer exposure
increased the signal, but 1000 ms saturated some pixels. The post-analysis also
reports responses excluding every pixel that reached full scale; this does not
qualify photometric linearity under uncontrolled illumination and unverified
temperature. Distinct payloads and correct host correspondence alone cannot
prove that every detector exposure is physically fresh.

The profiling harness `tmp/profile_winusb_stages.py` used 40 physical 100 ms
frames per run, CSV plus completed metadata and acknowledgement for every frame,
16 KiB log rotation and a five-frame retention window. Frames 2–10 provide the
unprofiled warm comparison below; frames 11–40 additionally ran cProfile. Both
baseline and final runs closed normally with 40 frames, no native error and
unchanged protected state. Source, runtime and cache state differ between runs;
these short measurements characterize this computer, not a latency guarantee.

| Unprofiled warm median | Original v4 / Python | Installed v5 / updated Python |
| --- | ---: | ---: |
| Read-only preflight | 0.00103 s | 0.00109 s |
| Cache admission / maintenance before request | 0.22515 s | 0.12072 s |
| Request receipt wait | 0.28698 s | 0.25443 s |
| Frame registration, now including deferred cleanup | 0.11772 s | 0.14782 s |
| Complete bridge capture call | **0.65584 s** | **0.56916 s** |
| CSV and durable experiment metadata | 0.41307 s | 0.43693 s |
| Save acknowledgement | 0.12431 s | 0.13342 s |
| Per-frame capture + export + acknowledgement | **1.26674 s** | **1.17314 s** |

Capture improved by about **13.2%** and the measured complete workflow by
**7.4%**. End-to-end medians are computed per frame, not by summing the displayed
stage medians. The earlier 0.714 s long-run result had different conditions and
is not the matched baseline. An intermediate v4/new-Python run measured 0.448 s,
but overlapped a broad test run and is not used as the final performance claim.

Profiling identified SQLite durable commits, export fsync and cache path/file
checks as substantial host costs. Cleanup of older saved frames now shares the
validated frame's registration transaction while the acquisition lock is held.
Capacity is still checked before every request; under pressure, cleanup and a
fresh inventory precede admission. Unsaved/active/failed evidence, full hash and
receipt checks, durability and normal cleanup rules remain in force. No database
durability setting, device check or native STOP/drain check was disabled.
Export/acknowledgement latency was not improved by this change. Evidence:
`tmp/v5-profile-before-01/`, `tmp/v5-profile-python-after-01/` and
`tmp/v5-profile-final-01/`, each with per-frame timings and cProfile output.

Validation after installation: **366 targeted Python/Qt tests passed** with
21 opt-in native tests skipped in that invocation. The separate p011 native
recipe/lifecycle/rotation invocation passed **39 tests**, including those
opt-in cases, using fake USB only. A broader full-repository run was deliberately
stopped before completion to avoid background load; no full-suite pass is claimed.
Independent review findings on close errors and rewritten saved evidence were
reproduced with failing tests and fixed before physical execution.

### Host export and cache measurement optimization (2026-10-14)

The installed native helper remains v5/p011 with the SHA-256 above; no driver,
USB protocol, exposure, accumulation, stop or scan-enable behavior was changed.
The `v6` prefix on the following local evidence directories identifies this
host-side comparison, not a new native runtime release.

- Completed export snapshots reuse a bounded, 16-entry metadata-service cache,
  keyed by resolved output and history paths. SQLite connections still open and
  close per operation; no connection is shared between worker threads. A reused
  history service detects and recreates a deleted optional index.
- Initial portable JSON, final portable JSON and export event fsync remain.
  Only the immediately superseded initial history-index update is omitted for
  an already-written export. Finalization still updates history. Ordinary
  experiment starts retain their previous indexing behavior. This also applies
  when reopening an existing sidecar for an updated export.
- A cache measurement pass validates each shared parent once, while inspecting
  every file's current size/type/reparse attributes. Parent validation is never
  cached across passes. Growth is still checked before each request, and a failed
  pass cannot publish partial size updates. Deletion, ownership, hash, receipt,
  quota, unsaved-evidence and durable-save guards remain unchanged.

`tmp/profile_winusb_host_v6.py` ran 60 physical 100 ms frames before and after
these changes, using the same installed v5 helper, CSV/metadata/acknowledgement
for every frame, 16 KiB log rotation and five-frame retention. No test suite ran
concurrently with either hardware profile. Frames 2–40 (39 samples) are the
unprofiled warm comparison; frames 41–60 have additional cProfile overhead.
These are new baseline measurements, not a reuse of the earlier 0.569 s result.

| Unprofiled warm median | Before | After |
| --- | ---: | ---: |
| Cache admission / maintenance | 0.12157 s | 0.03705 s |
| Complete bridge capture call | 0.59236 s | 0.49212 s |
| CSV and durable experiment metadata | 0.49601 s | 0.34282 s |
| Save acknowledgement | 0.16751 s | 0.17254 s |
| Per-frame capture + export + acknowledgement | **1.31054 s** | **1.05602 s** |

The measured complete workflow decreased **19.4%**, capture **16.9%**, and export
plus metadata **30.9%**. Save acknowledgement did not improve. Complete-workflow
medians are calculated from each frame's total, not by adding stage medians.
The corresponding 95th percentile decreased from 2.21439 s to 1.35657 s, but
these short sequential runs do not establish a latency guarantee. Initial
capture, including cache inventory and initialization, was 11.733 s before and
11.975 s after; this cold-start cost was not improved.

Both runs completed 60 frames and normal close with error 0, reaching log
segment 11 without reconnecting. Protected driver/configuration/process
snapshots matched within each run. Independent post-analysis checked all 120
raw payload hashes, CSV values, complete saved acquisition snapshots, request
and sequence correspondence, native receipt flags and final history entries.
Each run had 60 unique requests and payloads. This verifies host correspondence,
not controlled optical frame freshness or temperature. Automated scans remain
disabled, and the existing measurement processes were not restarted; an already
running application loads the updated Python code after its next normal restart.

Evidence: `tmp/v6-host-before-01/`, `tmp/v6-host-after-01/` (including
`comparison.json`), `tmp/analyze_winusb_host_v6.py`, and source snapshots in
`tmp/v6-source-before/` and `tmp/v6-source-after/`.

Validation: the focused performance/cache/metadata and two GUI modules passed
**38 tests**. Separate native fake-USB retention/rotation tests passed **2 tests**
(60 and 36 frames). The broad related invocation finished with **379 passed,
21 skipped and 2 GUI waiting failures**; it is not a full pass. Both affected GUI
modules subsequently passed alone (**17 tests**). An in-memory run of the saved
pre-change production sources also reproduced the metadata-finalization waiting
failure (369 passed, 21 skipped, 1 deselected, 1 failed). The combined-process GUI
test interaction remains unresolved; no GUI timeouts were relaxed to hide it.
Independent review caught the reopened-sidecar indexing omission; its regression
failed before the fix and passed afterward, and the final patch was re-reviewed.
