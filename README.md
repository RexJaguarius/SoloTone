# SoloTone — Guitar & Bass Amp Processor · Pedals · Looper · Tuner · Metronome

A fully graphical desktop app (Tkinter) for guitarists and
bassists: a real-time amp/FX processor, a pedal-effects chain, a
multi-layer looper, a chromatic tuner (with a dedicated Bass mode), and a
sample-accurate metronome — all running locally, with no telemetry. The only
thing that can use the network is the optional AI tone feature, and only when you send a request.

## Features

**Layout**
- **Top bar, always visible:** START AMP, and the current profile with Save, Load and a shortcut to the Library
- **Rig tab:** the whole signal path on one screen, drawn as a chain of tiles joined by a light-blue line:
  Input, the pre-amp pedals, the Amp (NAM model, cabinet IRs, EQ), the post-amp pedals and Output. Click any
  tile to open its settings in the panel below: the Input tile holds the audio input, input gain, noise gate and
  hum filter; the Amp tile the NAM model, IRs and EQ; the Output tile the audio output, block size, levels and
  Master Volume; each pedal its own controls. Pedals are dragged to reorder or onto the Inactive tray to bypass
- **Play tab:** Looper, Record and Metronome (pill buttons switch between them); the tuner stays in the footer
- **Library tab:** a searchable list of every Tone Profile in your profiles folder, grouped by folder, with a
  preview of its notes; double-click to load. The notes for the current profile are edited here too
- **Settings tab:** Keybinds and MIDI, Window and appearance, and (when the add-on is present) Tank-G

**Amp / FX Processor** (Rig tab: Input, Amp and Output tiles)
- Low-latency duplex audio stream: reads your instrument input, writes
  processed audio to your output device in real time
- **NAM (Neural Amp Modeler) amp modeling** via a from-scratch numpy
  WaveNet inference engine — no PyTorch required. Loads `.nam` capture
  files (WaveNet architecture, including SlimmableContainer-wrapped
  files); LSTM-architecture captures are not supported
- Up to **5 cabinet IR slots** (WAV impulse responses — 8/16/24/32-bit
  integer PCM, 32/64-bit float, and `WAVE_FORMAT_EXTENSIBLE` headers, all
  parsed directly rather than through Python's stdlib `wave` module,
  which rejects float and EXTENSIBLE WAVs outright — auto-resampled to
  44.1 kHz), each with an editable label, A/B tagging, and instant A/B
  toggle; overlap-add FFT convolution, sized to the nearest fast FFT
  length so an unlucky IR length can't quietly cost 10x the CPU it should
- **Blend A/B** — mixes the A and B cabinet IRs at an adjustable ratio
  instead of only ever hearing one or the other; both the on/off toggle
  and the blend ratio are mappable to a keybind or MIDI knob like
  anything else in the app
- **5-band EQ** (low shelf 100 Hz, peaking 400 Hz/1 kHz/2.5 kHz, high shelf
  6 kHz, ±15 dB each) laid out as vertical faders in a row, like a
  hardware graphic EQ pedal, plus a separate Level fader (±15 dB) for
  trimming overall output back to a usable level after a heavy cut/boost
- **Noise gate** — Standard (fixed 3 ms attack / 60 ms release) or **Smart**: opens at the
  threshold but only closes 6 dB lower, holds open for a set time, closes to a
  chosen depth instead of always to silence, and a Hush control fades a dying note
  into the noise rather than chopping it. Saved in Tone Profiles
- **Hum Filter** — cascaded notch filters at the mains frequency and its
  next two harmonics (50/60 Hz), applied ahead of everything else
  including the tuner
- Input gain (−12 to +24 dB) and output gain (−24 to +12 dB)
- **Host API selector** (WASAPI/WDM-KS/DirectSound/MME) so the device
  lists match Windows' own Sound Settings instead of showing every
  physical device duplicated once per API
- **Audio device selections persist across sessions** (Host API, Input,
  Output, Tuner input) — if a saved device is gone next launch (unplugged,
  renamed), it falls back to System default with a warning naming exactly
  which one couldn't be found, instead of silently picking the wrong
  device
- Audio device, level, noise gate and hum filter settings live on the
  Input and Output tiles' pages on the Rig tab. **Start Amp** sits in the
  top bar, always visible whichever tab is open
- Adjustable audio block size (256/512/1024/2048 samples — smaller sizes
  were dropped after real-world testing showed they can't keep up with a
  full NAM+IR chain), live xrun counter and latency readout
- NAM and IR file paths persist across sessions and reload automatically
  on launch, and the Load NAM/Load IR dialogs remember the last folder
  browsed instead of always resetting to the bundled `nam/`/`irs/` folders

- **Master Volume** — a global output trim (-40 to +6 dB) saved with the
  session, never with a Tone Profile, so loading a profile can't change
  how loud your monitors are; mappable to a MIDI knob
- **Match level** — renders a synthetic playing signal through the whole
  chain offline (pedals, NAM, cab IR, EQ) and sets Output Gain so every
  profile lands at -18 dBFS RMS, taking out the huge volume differences
  between amp captures. Output Gain spans -24 to +42 dB for the quietest
  captures

**Pedals** (effects chain, before and after the amp)
- Tuner Mute
- **Compressor** (tube-style) — Threshold/Ratio/Attack/Release/Makeup gain
  with a soft-knee gain curve, plus a Warmth control that blends in
  asymmetric tube-style saturation
- Wah — Manual mode (position slider, or a keybind/MIDI Up-Down pair)
  or Auto sweep mode (Rate + Intensity), or Envelope mode (the filter follows
  how hard you play: Sensitivity, Decay, Wah / Band / Low-pass / High-pass,
  sweep Up or Down), all working within an adjustable
  Range (Hz) instead of a fixed sweep band; the default range is
  guitar-voiced, with an in-app hint that bass typically wants it lower
  (e.g. 150–800 Hz)
- Rotary speaker — a Leslie-style horn and drum that swirl at Slow or Fast (with the
  rotors speeding up and slowing down between them) or stop on Brake; Depth, Level and
  adjustable Slow/Fast rates, in the spirit of the Keeley Dark Side's rotary. A MIDI
  trigger flips Slow/Fast
- **Pitch shifter** — up to two voices from -12 to +12 semitones (octaves, fifths,
  harmonies) with fine tune in cents, so it also works as a detuner; Mix runs from dry to
  shifted voices only. Sits ahead of the fuzz by default
- Fuzz — Fuzz Face (asymmetric germanium-style clip), Tone Bender (more gain,
  tighter low end, mid hump) or Big Muff
  (cascaded hard clip with Full/Flat/Scoop tone voicings)
- **Distortion** — 4 selectable voicings: Boss DS-1 (boxy, compressed hard
  clip), ProCo RAT, MXR Distortion+ (asymmetric diode clip), and Metal
  (cascaded clipping with a mid-scoop EQ)
- Overdrive / Boost — Tubescreamer-style mid-hump drive, **Klon**
  (transparent parallel clean + treble-lifted drive), **Blues Driver** (open,
  dynamic two-stage drive that keeps the lows), or clean boost
- **Phaser** — four-stage allpass phaser (rate, depth, feedback)
- Chorus / Flanger / **Vibrato** / **Doubler** (rate, depth, mix; vibrato is
  always fully wet, the doubler is a short drifting delay)
- **Tremolo** — rate, depth and a shape control from smooth sine to choppy
- Delay — Tape or Digital voicing, manual time or BPM-linked to the
  metronome (dotted-8th / quarter / half note)
- Reverb — **Room** (the original Schroeder reverb), **Plate**, **Spring**,
  **Cloud** or **Shimmer** (size, decay, damping, mix; decay and damping apply to the
  last four; Shimmer feeds the tail back an octave higher, with its own amount control)
- Every effect has its own bypass, so pedals can be clicked in and out
  independently while playing
- **Per-pedal mini-presets** — each pedal's own section has Save
  Preset…/Load Preset… buttons, capturing just that pedal's settings
  (`.stpedal` files) separately from Tone Profiles, so a favorite pedal
  setting can be reused across different amp profiles instead of being
  locked inside whichever one it was saved in. Loading refuses a preset
  saved for a different pedal rather than silently applying the wrong
  fields
- **Reorderable chain, before and after the amp** — Move up/down controls
  on each pedal let you restack the signal order (e.g. fuzz before wah vs.
  after); the order persists across sessions. The chain has an **AMP**
  marker for where the NAM amp, cab IR and EQ sit: pedals before it feed
  the amp (compressor, wah, fuzz, distortion, overdrive, phaser), pedals after it
  run on the amp's output (chorus, tremolo, delay, reverb — so repeats and tails
  aren't crushed by a distorted amp). Each pedal has a **Move post-amp /
  Move pre-amp** button. A **Reset to Default Order** button restores the
  factory sequence (Compressor → Wah → Fuzz → Distortion → Overdrive →
  Phaser → AMP → Chorus → Tremolo → Delay → Reverb) in one click. Profiles
  saved before the amp marker existed keep every pedal ahead of the amp, and
  profiles saved before the phaser and tremolo get them added (off), so they
  sound exactly as they did
- **Inspector panel** — click a pedal on the board and its controls open in a panel
  docked to the bottom of the tab, like an IDE's bottom panel. Each pedal you open
  gets its own tab in the panel (with a close button); the panel is resizable (drag
  its top edge), can be maximized, and scrolls inside itself, so the page never
  becomes one long scroll. Controls are grouped into small cards that flow to fit
  the width. Which pedals are open, which one is showing and the panel's height
  persist across sessions. The header holds Enabled, Save/Load preset and the
  pedal's position (Earlier / Later, Pre/Post-amp)
- **Pedalboard** — small stompbox tiles at the top of the tab. The **chain** holds
  the pedals that are switched on, in signal order, with the AMP block marking where
  the amp, cab and EQ sit; the **inactive tray** below it holds the pedals that are
  off, dimmed. Each tile shows the pedal's name, its current type or main setting
  (e.g. Spring, Blues Driver, 5.0 Hz), PRE or POST amp, and an LED dot that lights
  **red** when the pedal is on (fixed, regardless of the app's accent color). The
  LED has its own strip above the icon, so it never covers anything. **Click** a
  tile to open it in the inspector (it is outlined while shown); click the **LED**
  to switch the pedal on or off; **drag** a tile to reorder it, onto the tray to
  switch it off, or from the tray onto the chain to switch it on at that spot.
  Requires the optional `Pillow` package (see Setup); without it every pedal opens
  as a tab in the inspector instead

**Tone Profiles** (top bar and Library tab)
- **New** starts a blank rig that belongs to no file yet. Quitting or starting a new profile asks first if there are
  unsaved changes, the profile you were on comes back at the next start, and loading a profile offers **Undo**
- A **status line** at the bottom of the window reports what just happened, with a history of recent messages; the
  tuner strip above it can be folded away
- **Save Profile… / Load Profile…** capture a whole recallable sound in
  one file: NAM path, all 5 IR paths + active slot + labels, the entire
  pedal chain (every effect's parameters plus chain order), any MIDI
  controller mappings for the pedals, 5-band EQ + Level, noise gate
  threshold, input/output gain, hum filter, and the guitar/bass tuning
  preset
- **AI tone** (Rig tab, "AI tone…"): describe a sound in words and get pedal settings, EQ, gain and up to four scenes. Copy a
  ready-made prompt into any chat AI you already use (free) and paste its answer back, or, optionally, ask Claude directly with your
  own Anthropic API key (billed separately by Anthropic, not covered by a Claude subscription; sent only to api.anthropic.com; only
  your description, the amp/cab file names and the settings' names and ranges are sent, never audio). Every
  value is clamped to the real range of its control before it reaches the rig, and **Undo** brings your previous scenes back.
- **Four scenes per profile (A to D)**, switched from the top bar, with a MIDI pad or a key (Settings, under Transport).
  A scene is a variation of the sound: which pedals are on and their settings, the EQ and the input/output gain. The
  capture, the cab IRs and the order of the chain stay the same. An empty scene starts as a copy of the one you are on;
  right-click a scene to rename or clear it. Scenes are saved with the profile (Save…); a profile saved before scenes
  existed simply opens on scene A
- **Tank-G live mode** (only with the optional Tank-G add-on): a Go live switch in the top bar plays the profile on a
  Tank-G running UltraRig and keeps the pedal in step as you play: pedals on and off, knobs, EQ, gains and scenes A to D
  are sent as you change them. Nothing is stored on the pedal, no preset is overwritten; USB audio is not used, only the
  serial port. With two or more scenes, footswitches 1 to 4 pick scenes A to D while live
- A **Notes** box under the Save/Load buttons is saved with the profile —
  pickup position, guitar volume/tone settings, playing tips
- Stored as JSON with its own `.stprofile` extension, in their own
  `profiles/` folder (alongside `nam/` and `irs/`) — built to extend, with
  a format-version number separate from the app version
- Loading a profile whose NAM or IR file can't be found shows an error
  naming exactly which file(s), while still applying everything else in
  the profile
- A profile is a whole sound, not a patch — loading one clears the
  current NAM and all 5 IR slots first, rather than merging with whatever
  was loaded before it

**Looper**
- Up to **10 layers**, loop length 1–60 s (10 preset lengths)
- Manual mode (arm/record/stop per layer) and Auto mode (hands-free
  sequential recording)
- Records the amp's fully processed output (post-NAM, post-IR, post-EQ) —
  the metronome click is mixed in only at the very final output stage,
  after the looper's recording tap, so muted or not, it's never
  captured into a loop layer
- Progress bar, per-layer status dots, and a layer list with durations
- **Per-layer mute** — a Mute/Unmute button on each layer row silences just
  that layer's playback (recording is unaffected); toggle any combination
  on the fly while the loop keeps playing
- **Export to WAV** — each layer has its own Export… button for its raw,
  unmixed audio, and a top-level Export Mix… button saves the full loop
  exactly as currently heard (muted layers excluded, at the current
  volume) — both write standard 16-bit PCM WAV files any DAW can open
- Integrated directly into the amp's audio callback — no separate stream

**Recording & Re-amp** (REC strip in the footer of every tab, Record tab)
- One click records a take as **two mono 32-bit float WAVs**: the
  processed sound and (optionally) the raw dry guitar, sample-aligned,
  that open straight in Audacity, Audition or any DAW
- Taken after Output Gain but before Master Volume and the metronome, so
  the click and your monitoring level are never in the file; looper
  playback is an opt-in checkbox
- Live peak meter with a clip warning, a timer, and Open / Show-in-folder
  buttons; asks for a save folder the first time (default
  `Documents/SoloTone Recordings`). Record Start/Stop is mappable to a MIDI
  pad/footswitch or a key
- Disk writing happens on its own thread, so recording can't cause audio
  dropouts; a take cut short by a crash is still a valid file
- **Re-amp** any WAV (any sample rate or bit depth, mono or stereo) through
  the current amp, cab, EQ and pedals, faster than real time, saved next to
  the source with a tail so reverb and delay finish

**Metronome**
- Tempo 30–250 BPM, via +/- buttons, a slider, or **tap tempo**
- Selectable beats-per-measure (1–12) with the downbeat visually accented
- Subdivisions: quarter notes, eighth notes, triplets, sixteenth notes
- Live flashing beat-light display on the Metronome tab, plus a small
  **persistent beat light** in the footer strip (visible on every tab) so
  you can watch the beat while looking at any other part of the app
- Volume control, and a **Mute** toggle that silences the click audio
  while leaving the beat scheduling (and both beat-light indicators)
  running — useful for a silent visual metronome while recording loops
- **5 synthesized sound kits** (no audio samples/downloads — everything is
  generated on the fly with numpy): Classic Beep, Mechanical Click, Wood
  Block, Cymbal & Crash (additive mix buffer so the crash rings out
  naturally under following beats), Digital Blip
- A **Preview** button plays the accent/main/sub sounds of the selected
  kit so you can audition before starting
- Sample-accurate click scheduling (runs in the audio callback itself, so
  timing doesn't drift the way a `sleep()`-based loop would)

**Tuner** (persistent footer strip, visible on every tab)
- Real-time pitch detection from your microphone or the amp's raw input
  (normalized square-difference method with parabolic interpolation for
  sub-cent precision), tracking as low as ~40 Hz in Guitar mode. It judges
  how periodic the signal is, not how loud, so low-output pickups work, and
  it subtracts 50/60 Hz mains hum before detecting
- Large note + octave display, frequency readout, and a sweeping cents
  needle gauge (±50 cents)
- Adjustable A4 calibration, 430–450 Hz
- Transposing-instrument display modes: Concert (C), Bb, Eb, F
- Built-in reference-tone generator (pitch pipe) for all 12 notes
- **Guitar tuning presets** — 14 built-in tunings (Standard, Eb/D
  standard, Drop D/C/B/A, Open G/D/E/A/C, DADGAD, Double Drop D) with a
  string readout. With a tuning selected the note display **snaps to that
  tuning's strings** — play E and it shows E2 and how many cents off, not
  every sharp and flat — and only switches strings after a steady reading.
  Pick **None (chromatic)** for the raw nearest note (accent color in
  tune, amber close, red off)
- **Panic** — a button in the footer's bottom row (and a keybind/MIDI
  target, mappable like anything else) that immediately silences all
  output — the live signal, the looper's own already-playing-back loop
  layers, and the metronome click — without stopping or resetting
  anything underneath, so un-panicking picks back up exactly in sync
- **Guitar / Bass instrument toggle** — switches the tuning dropdown to 3
  bass presets (Standard EADG, 5-String BEADG, Drop D DADG), shows only as
  many string boxes as that tuning has strings (4 or 5, not always 6),
  and retunes the detector for bass's lower range (floor down to ~24 Hz
  for a 5-string low B, ceiling lowered too — a naive autocorrelation
  stays falsely self-correlated at very short lags for a fundamental far
  enough below the ceiling, which silently defeats detection otherwise —
  and a longer analysis window). A saved session or profile with a bass
  tuning switches the toggle back to bass automatically on load

**Settings**
- **Sections are collapsible** — click any section's title bar (▼/▶) to
  collapse or expand it; each section remembers its state across
  restarts. The Pedals tab has no collapsible sections: its pedals open in
  the inspector panel (see Pedals, above)
- **Keybinds** — maps any keyboard key to any of the same functions the
  MIDI Controller section below can map to a knob or pad, via the same
  generic "Learn" system (click Learn, then press a key). A knob-style
  control (pedal drive/mix/rate, EQ bands + Level, input/output gain,
  noise gate threshold, wah position) becomes an **Up/Down key pair**
  instead of one key — a keypress is a discrete nudge, not a knob's
  continuous sweep — stepping by a shared, configurable percentage of
  that control's range. Toggle/trigger functions (pedal on/off, tap
  tempo, transport, etc.) map to a single key, with the same tap-toggles/
  hold-cycles-mode behavior as a MIDI pad (see below). Global (skips
  automatically while a text field like an IR label or the BPM spinbox
  has focus). Mappings persist in the app's saved settings, independent
  of whichever Tone Profile is loaded — a keyboard layout is part of your
  setup, not part of a particular sound
- **Window** — keep the app window always on top, and optionally confirm
  before quitting while the amp is still running
- **Appearance** — pick a custom accent color and background color with
  a real color picker (default accent is teal, `#1F7E89`).
  Choosing either rebuilds the whole window immediately — whichever tab
  you're on stays selected — and both colors are saved with the rest of
  your settings. A **Reset to Default Theme** button restores the
  factory colors in one click. The Pedalboard's on-LEDs are the
  one exception — they're always red, not the chosen accent (see Pedals,
  above)
- **MIDI Controller** — map any class-compliant USB-MIDI controller's
  knobs (Control Change) and pads/buttons (Note On/Off) to SoloTone
  controls via a generic "Learn" system (click Learn, then move the
  knob or hit the pad — nothing hardcoded to one device). Knobs drive
  ~20 continuous controls (pedal drive/mix/rate, all 5 EQ bands + Level,
  input/output gain, noise gate threshold, wah position); pads toggle
  every pedal on/off plus the tuner mute, or fire one-shot actions (tap
  tempo, amp/metronome/tuner start-stop, loop record/stop, cabinet IR
  A/B). A quick tap on a pedal's on/off pad toggles it; **holding the
  pad past ~450ms instead cycles that pedal's emulation type** (e.g.
  Distortion: DS-1 → RAT → Distortion+ → Metal → …) — one pad, two
  functions, like a footswitch with a hidden second click. Wah Position
  can be mapped either way: as a single knob (absolute sweep) or as a
  **pad pair** (Wah Position Up / Down, each a step-nudge) — a momentary
  pad press can't represent a continuous 0-127 value on its own, so the
  pair is the pad-only alternative. Every pedal slider/mode selector
  updates live on screen when driven by MIDI, not just when you touch it
  with the mouse. **Pedal mappings travel with the loaded Tone Profile**
  (which knob/pad drives which pedal is part of "the sound," the same
  way the pedal chain itself is); mappings for everything else (EQ/amp,
  transport, looper, tuner) stay global across every profile, since
  that's controller wiring, not part of the sound. Requires the optional
  `python-rtmidi` package — the app runs fine without it, just without
  MIDI control
- **LPD8 mk2 pad LED feedback** (experimental, off by default) — an
  "Enable LPD8 mk2 pad LED feedback" checkbox lights each pad to match
  what it's mapped to: a pedal's own color when on and dark when off
  (Panic shows red), and a brief white flash on press for one-shot pads
  like Tap Tempo. This isn't official — Akai doesn't document a way to
  drive this specific model's pad LEDs from incoming MIDI — so it's
  built on a third-party-reverse-engineered SysEx sequence instead;
  verified directly against real hardware (not just that the bytes
  match the spec) before shipping. Every other controller's pads just
  don't light, the same as if the checkbox were off

**Shared audio streams**
When the amp is running, the Metronome and Tuner automatically share its
duplex stream instead of opening their own — this avoids device-conflict
errors that would occur if each tool tried to claim the same hardware
independently.

**Session persistence**
BPM, beats/subdivision, sound kit, A4 calibration, transposition, loop
length/layers/mode, IR slot labels and active slot, block size, guitar
tuning preset, selected pedal states, pedal chain order, keybind mappings,
collapsed-section state, theme colors, and window settings, and the loaded NAM/IR file
paths are all saved on close and restored on next launch.

## Optional: M-VAVE Tank-G / UltraRig

An optional add-on (the `tankg-bridge` folder) connects SoloTone to an M-VAVE Tank-G running the third-party
[UltraRig](https://github.com/manuaguirre9/ultrarig) firmware (tested on alphas 11 and 13). With it, a
**Tank-G** section appears in Settings, the Library gets **Load Live** and **Load Tank-G** buttons, and the top bar a **Go live** switch:

- **Send** a Tone Profile to a preset slot (the NAM capture, the cab IR and the pedal chain, fitted to the pedal's CPU and memory), with
  its four scenes as the pedal's scenes, or just **play** it on the pedal without saving
- **Live mode** turns SoloTone into the pedal's remote: pedals, knobs, EQ, gains and scenes are sent as you change them, and nothing is
  stored on the pedal. It uses only the USB serial connection, not USB audio
- It never deletes anything from the pedal and asks before replacing a preset
- **Load Tank-G** in the Library copies a profile into the preset slot chosen next to it, after a confirmation
- Stopping live mode puts the pedal back on the preset it was on. While live, footswitches 1 to 4 pick scenes A to D;
  loading a preset from the pedal itself stops live mode and leaves the pedal there
- **Footswitches** (Settings, Tank-G): set the pedal to Factory (taps pick presets) or Scenes (taps pick scenes A to D)
  and save that on the pedal. New: so far tested against a simulated pedal only, as is the stop on a preset load

It needs `pyserial` and the UltraRig firmware, and is not made or endorsed by UltraRig or M-VAVE. See `tankg-bridge/README.md`.

## If something goes wrong

SoloTone writes every uncaught error, with the last UI actions that led to it, to `solotone_error.log` next to the app (or
the `.exe`), and a hard crash to `solotone_crash.log`. Nothing is shown on screen: send those two files with a bug report.

## Setup

### Windows — packaged .exe

A standalone Windows build is available under `build/dist/` (or from
wherever it was distributed to you) — no Python install required. Just
run `SoloTone-v<version>.exe`. `SoloTone_User_Guide.docx` ships as a
plain sibling file next to it.

### From source (Windows / macOS / Linux)

```bash
python3 -m venv venv
source venv/bin/activate        # on Windows: venv\Scripts\activate
pip install -r requirements.txt
python solotone.py
```

### Linux note
`sounddevice` needs PortAudio, and Tk ships separately from Python on most
distributions. If you get an audio or `tkinter` import error, install them
first:

```bash
sudo apt install libportaudio2 portaudio19-dev python3-tk
```

### macOS / Windows
The `sounddevice` wheel bundles PortAudio, so `pip install -r
requirements.txt` is usually all you need. macOS will prompt for
microphone permission the first time you start the tuner — allow it in
System Settings → Privacy & Security → Microphone.

### Audio drivers: no ASIO
SoloTone does not support ASIO. The PortAudio build bundled with
`sounddevice` has no ASIO host API, so ASIO drivers (including ASIO4ALL or an
interface's own ASIO driver) won't appear and aren't needed. On Windows pick
your interface under **WASAPI** (the default) or **WDM-KS** in the Host API
dropdown on the Output tile's page (Rig tab).

## Recording into a DAW

SoloTone doesn't have a plugin (VST/AU) version — it's a standalone app
with its own audio stream — but its output can still be routed into a
DAW for recording:

1. Install a virtual audio mixer, e.g. [VoiceMeeter](https://vb-audio.com/Voicemeeter/)
   (free) or a simpler [VB-CABLE](https://vb-audio.com/Cable/) loopback.
2. Set SoloTone's Output device (Rig tab, Output tile) to the virtual
   input the mixer/cable exposes.
3. In your DAW, record from the matching virtual output device.

Prefer not to route audio at all? SoloTone also has its own **Record**
button (footer, every tab): it saves the processed sound and a dry copy as
WAV files that open directly in your DAW — see Recording & Re-amp above.
The virtual-cable route above is only needed to record SoloTone live
*into* a DAW track.

Plain VB-CABLE alone removes your live monitoring, since its virtual
output makes no sound — VoiceMeeter avoids that by fanning one output to
both your real speakers/headphones (for low-latency monitoring straight
from SoloTone) and the virtual cable feeding the DAW at the same time.

## Notes on accuracy

- The tuner uses time-domain pitch detection, which works well for
  monophonic input (a single guitar/bass string, a sung or played note).
  Chords or heavy background noise will confuse it, same as with hardware
  clip-on tuners.
- The transposition offsets (Bb=+2, Eb=+9, F=+7 semitones) follow the
  convention used by most commercial tuners for transposing instruments;
  double-check against your instrument's part if it matters for ensemble
  tuning.
- Everything runs locally with no telemetry. The one optional exception is **AI tone**: if you choose to ask Claude directly
  (your own API key), that request goes to api.anthropic.com. The copy-and-paste route never touches the network.

## Platform support & testing

Windows, macOS, and Linux are all supported. Every push runs an automated
smoke-test matrix on GitHub Actions (`.github/workflows/smoke-test.yml`)
across `ubuntu-latest`, `macos-latest`, and `windows-latest`: dependency
install, the pedal-chain DSP regression suite, an isolated MIDI port-listing
probe, and a full GUI build-and-close of the real app. Run the same checks
locally:

```bash
python tests/test_pedals_dsp.py      # DSP regression tests, no display needed
python tests/test_midi_ports_macos.py
python tests/test_app_smoke.py       # builds the real window; needs a display
```

That proves it launches and processes audio sanely on each OS; it can't judge
tone or feel, which still needs a person with a guitar. Current build:
**1.0.7-rc2** (release candidate 2).

Layout: `solotone.py` (app/GUI), `pedals.py` (pedal-effects DSP),
`nam_engine.py` (Neural Amp Modeler inference), `version.py` (version +
changelog), `tests/`, `website/`, `build/` (Windows .exe packaging).

## Support

SoloTone is free to use. If it's useful to you, you can tip the developer on [Ko-fi](https://ko-fi.com/rexjaguarius).

## License

SoloTone is source-available under the [PolyForm Shield License
1.0.0](LICENSE): you can use it, including commercially (recording, gigging),
and modify it, but you can't use it to build a product that competes with
SoloTone. It is not an OSI-approved open-source license. Third-party
attributions and license texts are in [NOTICES](NOTICES). Outside code
contributions aren't being accepted at this time; bug reports and ideas are
welcome via the contact page or GitHub issues.

## Full documentation

See [SoloTone_User_Guide.docx](documents/SoloTone_User_Guide.docx) for the complete
tab-by-tab user guide, and [version.py](version.py) for the build changelog.
