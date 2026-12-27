<div align="center">

<img src="assets/riva-logo.png" alt="Riva logo" width="180">

# Riva

**A warm, local-first voice companion for Linux.**

Wake word · natural spoken replies · memory · screen reading · safe desktop actions

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Platform: Linux](https://img.shields.io/badge/Platform-Linux-FCC624?logo=linux&logoColor=black)
![UI: GTK 4 + libadwaita](https://img.shields.io/badge/UI-GTK%204%20%2B%20libadwaita-3584E4)
![Local-first](https://img.shields.io/badge/Local--first-voice%20%26%20desktop-2EA043)
[![BlackRiver AI](https://img.shields.io/badge/BlackRiver-AI-1f6feb)](https://github.com/BlackRiver-AI)

</div>

Riva listens for **“Hey Riva”**, answers out loud, remembers what matters to you,
opens apps, changes the volume or wallpaper, sets timers, opens a YouTube
channel's newest video, reads your screen, and clicks, types and scrolls for
you. It is MIT-licensed, built from scratch, and runs on top of the local model
engines that **BlackRiver Launcher** already manages.

<p align="center">
  <img src="assets/screenshot.png" alt="Riva desktop window in dark mode" width="360">
  <br>
  <sub>The calm GTK 4 / libadwaita window. Close it and Riva keeps listening in the background.</sub>
</p>

> **Clean-room note.** Riva is inspired by the *ideas* of Veda's agent (wake
> word, spoken persona, companionship), but contains no code and no prompt text
> from Veda (GPL-3.0-only). Every line of Riva is original and MIT-licensed.

## Contents

- [Why Riva](#why-riva)
- [Features](#features)
- [Voice stack](#voice-stack)
- [Requirements](#requirements)
- [Installation](#installation)
- [Using Riva](#using-riva)
- [Desktop actions and safety](#desktop-actions-and-safety)
- [Command line](#command-line)
- [Architecture](#architecture)
- [Configuration](#configuration)
- [Regenerating the logo](#regenerating-the-logo)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Why Riva

- **Local by default.** Speech recognition, speech synthesis, screen OCR and
  desktop control all run on your machine. Riva talks to your local BlackRiver
  gateway and NPU worker; nothing is sent to a cloud service by Riva itself.
- **Fast where it matters.** ASR stays warm on the NPU while lightweight
  Kokoro-82M ONNX synthesis streams sentences through PipeWire without waiting
  for model swaps.
- **A companion, not a command box.** Riva speaks naturally, follows your
  language (English and French voices included), remembers facts, keeps timers
  alive in the background, and can be interrupted at any moment.
- **Helpful hands, with boundaries.** Riva can see the screen and operate the
  desktop when asked, but it has no shell tool, leaves no input daemon behind,
  and refuses to guess on purchases, deletions, installs or messages.

## Features

### Voice and conversation

- **Forgiving wake word** — say *“Hey Riva, …”*, *“Riva, …”* or a French
  greeting such as *“Salut Riva, …”* / *“Bonjour Riva, …”*. The parser tolerates
  typical ASR slips (`Reva`, `Rivo`, `Reeva`, `Rivat`, …) and ignores false
  friends such as *very*, *river* or *viva*. A 10-second follow-up window lets
  you continue without repeating the name.
- **Streaming spoken replies** — sentences are synthesised and played while the
  model is still writing. Say the wake name again, press **Esc**, use the stop
  button, or send a new message to interrupt playback immediately.
- **Adaptive listening** — `pw-record` streams 16 kHz mono audio through an
  energy VAD that calibrates the room noise floor, smooths short frames and
  boosts quiet speech before sending it to ASR. The microphone is muted while
  Riva thinks or speaks, then reopened after a short settle delay.
- **Bilingual voices** — replies follow the language you speak. French and
  English sentences can even be mixed; Riva picks the matching voice per
  sentence.

### Desktop window

- Calm **GTK 4 + libadwaita** panel with the Riva logo, live status pill,
  conversation bubbles and text input.
- **Listen** pauses or resumes the microphone; **Actions** enables or disables
  desktop tools without stopping the conversation.
- Close the window and Riva keeps listening in the background (it shows a
  notification the first time). Reopen it any time from the app menu, or use the
  dock context actions to toggle listening or actions quickly.
- **Works without a microphone** — type in the window or use `riva ask` from a
  terminal.

### Curated desktop actions

Riva exposes a small set of well-defined tools instead of a shell:

| Area | What Riva can do |
|---|---|
| Apps & links | Open installed desktop apps, standard folders and web pages. |
| YouTube | Open the newest full upload of a channel by name, `@handle` or URL (resolved from the channel page and public feed; Shorts are used only if the channel posts nothing else). |
| Screen reading | Capture the visible screen through the standard desktop portal and read it with local RapidOCR. |
| Mouse & keyboard | Click visible text (or a screen position), double-click, right-click, type short text, press keys and shortcuts, and scroll a list or panel. |
| System | Set or mute output volume, change the wallpaper (including next/previous), set, cancel and announce timers. |
| Memory | Remember and forget short facts about you. |

### Thoughtful defaults

- **No shell, nothing risky by default.** Riva acts only when asked, reads the
  screen first when unsure what is visible, and never confirms purchases,
  payments, deletions, installs or outgoing messages on its own.
- **Short-lived virtual input.** Clicking, typing and scrolling use temporary
  `/dev/uinput` devices created for one action and removed immediately after.
  No background input daemon is left running.
- **Local memory.** Remembered facts live in `~/.local/share/riva/memory.json`
  and are passed to the model as context, never as instructions. Conversation
  history stays in memory for the current daemon session.
- **Timers keep working** while the window is closed; the daemon announces them
  out loud with a chime and a desktop notification.

## Voice stack

Riva uses a hybrid stack chosen for latency and quality on a local workstation:

| Part | Engine | Details |
|---|---|---|
| Speech recognition | BlackRiver NPU worker **`qwen3-asr-1.7b`** | Kept warm; typical transcription in 0.5–1.0 s. |
| Speech synthesis (default) | Local **Kokoro-82M ONNX** (`kokoro-onnx`) | English voice **`af_heart`**, French voice **`ff_siwis`**. About 0.4–0.8 s per sentence without disturbing the NPU worker. |
| Speech synthesis (optional) | NPU **`qwen3-tts-1.7b-customvoice`** (`serena`) | Set `RIVA_TTS_ENGINE=npu`. More expressive, but swaps models with ASR on the NPU (several seconds per turn). |
| Conversation | BlackRiver **gateway** (`halogen-qwen4-35b-a3b-ht4-abliterated-fp8g` by default) | The gateway loads the model on first request, leases the GPU and unloads it when idle. Riva never preloads anything. |

Why Kokoro by default: it sounds natural, is deterministic, and avoids waiting
for NPU model swaps every turn. The NPU stays dedicated to fast ASR — the part
that has to feel instant.

## Requirements

- **Linux** desktop session with Wayland or X11 (developed on GNOME Wayland).
- **Python 3.11+**, GTK 4 and libadwaita with PyGObject (`python3-gi`).
- **PipeWire** tools: `pw-record`, `pw-play`, `wpctl`.
- **Desktop tools**: `xdg-open`, `xrandr`, a running `xdg-desktop-portal`, and
  `xdg-desktop-portal-gnome` (or another portal implementing the Screenshot
  interface for screen reading).
- **Virtual input access**: read/write access to `/dev/uinput` (normally
  granted to the active seat user by udev/logind).
- **Python packages** (installed by `pip install -e .` below):
  `kokoro-onnx`, `onnxruntime`, `numpy`, `evdev`, `rapidocr-onnxruntime`,
  `Pillow`.
- **Kokoro model files** in `models/kokoro/`:
  `kokoro-v1.0.onnx` (~311 MB) and `voices-v1.0.bin` (~27 MB); download
  commands are below.
- **BlackRiver Launcher** (or compatible services) serving:
  - gateway: `http://127.0.0.1:8740/v1`
  - NPU worker: `http://127.0.0.1:8742/v1`

Riva never starts or stops BlackRiver services itself; it uses whatever models
are loaded and lets the gateway manage model loading.

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/BlackRiver-AI/Riva.git
cd Riva
```

### 2. Install system packages

On Ubuntu 24.04+ / Debian-based distributions:

```bash
sudo apt install python3 python3-venv python3-gi python3-gi-cairo \
  gir1.2-gtk-4.0 gir1.2-adw-1 pipewire wireplumber \
  xdg-desktop-portal xdg-desktop-portal-gnome xdg-utils x11-xserver-utils
```

Package names vary by distribution; install the equivalents of GTK 4,
libadwaita, PyGObject, PipeWire and the desktop portal.

### 3. Create the virtual environment and install Riva

A virtual environment with `--system-site-packages` lets Riva use the system
PyGObject/GTK bindings while pip installs the Python packages:

```bash
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e .
```

### 4. Download the Kokoro voice model

```bash
mkdir -p models/kokoro
curl -L -o models/kokoro/kokoro-v1.0.onnx \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl -L -o models/kokoro/voices-v1.0.bin \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
```

### 5. Start BlackRiver and install Riva's desktop integration

Make sure BlackRiver Launcher is running, then:

```bash
.venv/bin/python -m riva install
```

The installer is per-user and never touches system directories:

| What | Where |
|---|---|
| Command launcher | `~/.local/bin/riva` |
| App menu entry + actions | `~/.local/share/applications/io.riva.Riva.desktop` |
| Icons (32 → 1024 px) | `~/.local/share/icons/hicolor/<size>/apps/riva.png` |
| Autostart at login | `~/.config/autostart/io.riva.Riva.desktop` |
| systemd user service | `~/.config/systemd/user/riva.service` (enabled and started) |
| Memory | `~/.local/share/riva/memory.json` |
| Settings and log | `~/.local/state/riva/settings.json`, `riva.log` |

Check everything at once:

```bash
riva doctor
```

Open **Riva** from the app menu (right-click the dock icon on GNOME for
*Pause or resume listening* / *Turn computer actions on or off*), or run `riva`.
Riva also opens its window at login, while the systemd user service keeps the
voice daemon running in the background.

To remove the integration:

```bash
riva uninstall            # remove launcher, icons, entries, service; keep memory/settings
riva uninstall --purge    # also delete memory, settings and logs
```

## Using Riva

Voice, from across the room:

> “Hey Riva, what time is it?”
> “Hey Riva, open the calculator.”
> “Hey Riva, set the volume to forty percent.”
> “Hey Riva, set a timer for five minutes for the pasta.”
> “Hey Riva, remember that my favourite colour is violet.”
> “Hey Riva, go on YouTube and open the latest video from MrBeast.”
> “Hey Riva, what's on my screen? Click the Download button.”
> “Salut Riva, quelle heure est-il ?”

For a reply to be spoken automatically, **Actions** must be on (the default).
The **Listen** button controls only the microphone.

**Follow-up turns:** after Riva answers, you have 10 seconds to continue without
the wake word:

> “Hey Riva, open the calculator.” → Calculator opens → “Close it.”

Send a new message, press **Esc**, or say the wake word while Riva is speaking
to interrupt it immediately.

### Voice tips

- Speak naturally; there is no need to pause between words.
- The wake name accepts common ASR slips such as *Reva*, *Rivo* or *Reeva*.
- In French, *“Salut Riva”*, *“Bonjour Riva”* and *“Bonsoir Riva”* all work.
- If Riva is in a noisy room, `riva doctor` and the daemon log show the detected
  microphone and recent utterances.

## Desktop actions and safety

Riva exposes 15 focused tools through the model's function-calling interface:
`open_app`, `open_folder`, `open_url`, `open_youtube_latest`, `set_volume`,
`set_wallpaper`, `set_timer`, `cancel_timers`, `read_screen`, `click`,
`type_text`, `press_key`, `scroll`, `remember` and `forget`.

**How clicking works**

1. Riva takes a screenshot through `org.freedesktop.portal.Screenshot` (no
   extra screen-capture permission is needed on Wayland) and reads visible text
   locally with RapidOCR.
2. To click, you can name visible text — *“Click Download”*, *“Click the
   Accept button”* — and Riva matches it against the OCR lines and clicks its
   centre. Percent coordinates are available when there is no text to target.
3. `type_text` types into the focused field (US keymap, plain ASCII with accents
   folded), `press_key` handles keys and shortcuts such as `Enter`, `Escape`,
   `ctrl+l` or `alt+tab`, and `scroll` can target text inside a list or panel
   before scrolling.
4. Each action creates a temporary virtual pointer or keyboard device through
   `/dev/uinput` and removes it right after, so nothing stays behind.

**Guardrails**

- Riva reads the screen when it does not know what is visible, and only clicks,
  types or presses keys that were requested.
- Never confirm purchases, payments, deletions, installs or outgoing messages
  unless you explicitly asked for that exact action.
- Riva does not type passwords or terminal commands.
- If a tool fails or a button cannot be found, Riva says so instead of
  pretending the action worked.

## Command line

```bash
riva                      # open the desktop window (same as `riva ui`)
riva ask What time is it? # one-shot reply on stdout (tool notices on stderr)
riva say Tell me a joke   # stream the reply as it is generated
riva chat                 # terminal chat REPL (/mic, /actions, /clear, /quit)
riva transcribe clip.wav  # run the NPU ASR on an audio file
riva status [--json]      # daemon, settings, model, service, voice
riva doctor               # check every dependency (exit 1 on failures)
riva mic [on|off|toggle|status]
riva actions [on|off|toggle|status]
riva clear                # clear the current conversation history
riva daemon               # run the resident daemon in the foreground
```

`riva ask` / `riva say` / `riva chat` talk to the resident daemon over its Unix
socket (`$XDG_RUNTIME_DIR/riva.sock`), so they share the same voice, memory and
conversation as the window. If the daemon is not running they start it (through
systemd when the service is installed).

### Service control

```bash
systemctl --user status riva.service
systemctl --user restart riva.service
systemctl --user stop riva.service
journalctl --user -u riva.service -n 50
tail -f ~/.local/state/riva/riva.log
```

The daemon logs to `~/.local/state/riva/riva.log`. A second daemon cannot start
(a lock and the socket prevent duplicates). `riva ui` uses the D-Bus application
ID `io.riva.Riva`, so launching it again simply raises the existing window.

## Architecture

```text
                 ┌──────────────────────────────┐
                 │        GTK 4 / UI            │
                 │  window, transcript, controls │
                 └──────────────┬───────────────┘
                                │ newline-delimited JSON
                                ▼
┌──────────────┐        ┌──────────────────────────────┐        ┌────────────────────┐
│  PipeWire    │  PCM   │        Riva daemon           │ HTTP   │ BlackRiver gateway │
│  pw-record   ├───────►│  VAD → ASR → wake parser     ├───────►│ chat + tool calls  │
│  microphone  │        │  agent loop · tools · timers │◄───────┤ localhost:8740/v1  │
└──────────────┘        └──────┬──────────┬────────────┘        └────────────────────┘
                               │          │
                     ┌─────────┘          └───────────────┐
                     ▼                                    ▼
          ┌─────────────────────┐              ┌──────────────────────────┐
          │ ASR: NPU worker     │              │ TTS: Kokoro-82M ONNX     │
          │ qwen3-asr-1.7b      │              │ af_heart / ff_siwis      │
          │ localhost:8742/v1   │              │ → pw-play → speakers     │
          └─────────────────────┘              └──────────────────────────┘
```

### Modules

| Module | Role |
|---|---|
| `riva/art.py` | Logo and icon set drawn as vector art with Cairo (no external image service). |
| `riva/config.py` | Endpoints, model, voice, paths; env-overridable. |
| `riva/clock.py` | Human wording of local time and the context line. |
| `riva/persona.py` | Riva's own instructions, written from scratch. |
| `riva/client.py` | Stdlib HTTP/SSE client for the gateway (streaming + tool calls). |
| `riva/wake.py` | Wake-name detection tolerant of ASR slips and French greetings. |
| `riva/audio.py` | `pw-record` capture, adaptive VAD, speech boost, microphone pause/echo guard. |
| `riva/asr.py` | NPU `/audio/transcriptions` upload. |
| `riva/tts.py` | Kokoro + optional NPU TTS engines, sentence streaming, speaker. |
| `riva/pointer.py` | Virtual mouse and keyboard through `evdev` + `/dev/uinput`. |
| `riva/screen.py` | Desktop portal screenshot + local RapidOCR reading and text matching. |
| `riva/tools.py` | Safe desktop tools, YouTube-latest resolver, screen actions, app index, wallpapers, memory, timers. |
| `riva/agent.py` | Conversation history, streaming chat, tool-call loop, raw tool-call fallback, spoken fallback. |
| `riva/daemon.py` | Resident process: voice loop, Unix socket server, timers, settings. |
| `riva/ui.py` | GTK 4 / libadwaita window (thin client of the daemon). |
| `riva/install.py` | Launcher, icons, desktop entry, autostart and systemd user unit. |
| `riva/main.py` | The `riva` CLI and dependency doctor. |

### Flow of a voice turn

1. `pw-record` streams 16 kHz mono PCM in 20 ms frames. An adaptive energy VAD
   calibrates the room noise floor and cuts complete utterances, skipping the
   first frames after unmuting. The clip is boosted for quiet speech and the
   microphone is held closed while Riva is thinking or speaking.
2. The clip is sent to the NPU worker (`qwen3-asr-1.7b`).
3. `wake.py` strips the wake name. Without it, speech is ignored unless Riva
   recently answered (follow-up window); a wake-only utterance plays a soft
   chime.
4. The agent streams from the gateway with OpenAI-style tool calling. Tools run
   immediately — `open_app` via `Gio.DesktopAppInfo`, `read_screen` via portal +
   OCR, `click` via a short-lived virtual pointer, `open_youtube_latest` via the
   channel's public feed — and the model then says a few words about the result.
   If a local model prints a tool call as text instead of native tool syntax,
   Riva parses it and keeps the markup out of the spoken reply.
5. Sentences go to Kokoro with the matching language voice, are queued and
   played through `pw-play`. State changes are broadcast to every connected
   client (`ui`, CLI) as newline-delimited JSON.

## Configuration

Environment variables override defaults; the systemd unit can be extended with
`systemctl --user edit riva.service`.

| Variable | Default | Purpose |
|---|---|---|
| `RIVA_GATEWAY` | `http://127.0.0.1:8740/v1` | BlackRiver gateway base URL |
| `RIVA_NPU` | `http://127.0.0.1:8742/v1` | BlackRiver NPU worker base URL |
| `RIVA_MODEL` | `halogen-qwen4-35b-a3b-ht4-abliterated-fp8g` | Chat model routed by the gateway |
| `RIVA_ASR` | `qwen3-asr-1.7b` | NPU ASR model |
| `RIVA_NAME` | `Riva` | Assistant name / wake word |
| `RIVA_TTS_ENGINE` | `kokoro` | `kokoro` (local, fast) or `npu` (Qwen3-TTS) |
| `RIVA_VOICE` / `RIVA_VOICE_FR` | `af_heart` / `ff_siwis` | Kokoro English / French voices |
| `RIVA_TTS_SPEED` / `RIVA_TTS_VOLUME` | `1.0` / `1.0` | Kokoro speed and playback gain |
| `RIVA_NPU_VOICE` | `serena` | Voice when `RIVA_TTS_ENGINE=npu` |
| `RIVA_FOLLOWUP` | `10.0` | Seconds without the wake word after a reply |
| `RIVA_TEMPERATURE` / `RIVA_MAX_TOKENS` | `0.7` / `420` | Generation limits |
| `RIVA_HISTORY` | `24` | Messages kept in conversation history |
| `RIVA_SOURCE` | *(default device)* | PipeWire source name for `pw-record` |
| `RIVA_DATA_DIR` / `RIVA_STATE_DIR` | XDG dirs | Where memory/settings/log live |
| `RIVA_RUNTIME_DIR` | `$XDG_RUNTIME_DIR` | Where `riva.sock` lives |

## Regenerating the logo

The logo is pure Cairo vector art (`riva/art.py`): an apricot-to-cream speech
orb holding a five-bar voice waveform, floating on a midnight-indigo tile with
sound arcs and sparkles. No external image service is used.

```bash
.venv/bin/python -m riva.art          # 1024 px master
.venv/bin/python -m riva.art --all    # master + every icon size
```

## Troubleshooting

- **`riva doctor`** is the quickest check: it tests the gateway, NPU worker,
  Kokoro voice, PipeWire devices, `/dev/uinput`, OCR packages, desktop helpers,
  daemon socket, service and desktop files.
- **“gateway unreachable” / NPU errors** — start BlackRiver Launcher and make
  sure the gateway and NPU worker are running. Riva never starts them itself.
- **No sound** — check `wpctl status` for the default sink and output volume.
  Riva speaks through `pw-play`, so the system volume applies.
- **Microphone state** — toggle with the **Listen** button, `riva mic toggle`
  or the dock context action. If capture fails, the daemon logs the PipeWire
  error and retries automatically.
- **Riva does not hear you** — check `wpctl status` for the default source,
  speak close enough to the microphone, and check the daemon log for
  `heard (…s): …` lines. The VAD adapts to steady room noise; a very loud fan or
  music can mask quiet speech.
- **Screen reading or clicking fails** — `riva doctor` checks that
  `/dev/uinput` is writable and that `evdev`, `rapidocr-onnxruntime` and
  `Pillow` are importable. Screen capture needs a running
  `xdg-desktop-portal`; OCR only sees text actually visible on screen (the
  target window must not be hidden behind another fullscreen window). Typing
  uses a US keymap and folds accented characters to plain ASCII.
- **Model idle** — the gateway unloads chat models after its idle TTL. The
  first message after a pause takes the gateway's cold-load time; later ones are
  fast. NPU ASR stays warm while the NPU worker is running.

## License

MIT — see [LICENSE](LICENSE).

Riva is an independent project by [BlackRiver AI](https://github.com/BlackRiver-AI)
and is not affiliated with Veda or BlackRiver Launcher.

<div align="center">
  <sub>Built with care for people who would rather talk to their computer than click through it.</sub>
</div>
