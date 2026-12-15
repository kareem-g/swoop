# Swoop — OpenAI Skydive Linux Alternative

**Talk, it clicks.** Voice + screen agent for Linux that works with any model.

![Swoop intro](assets/intro.gif)

*A 10-second tour. The same clip as video: [assets/intro.mp4](assets/intro.mp4).*

## Real run

![Swoop real run](assets/demo.gif)

*Real screen recording on Ubuntu/GNOME: a `gemma-4-31b` vision
planner opens Text Editor and makes a grocery list. Idle time trimmed
and sped up; actions untouched. Full clip:
[assets/demo.mp4](assets/demo.mp4).*

Swoop is a Linux desktop voice+screen agent. You talk or type; Swoop
watches the screen, a planner model streams back one command per line,
and Swoop executes each line the moment it lands — under a safety gate,
with dry-run as the default everywhere.

- **Voice or text in.** Hold Ctrl+Space (or the Talk button), say what
  you want, watch the in-app thinking panel stream each command as it acts.
- **Continuous screen sense.** Change-gated, downscaled, timestamped
  frames; multi-display aware; excluded apps are blanked, never sent.
- **Streamed execution.** Commands dispatch line-by-line while the
  model is still writing the next one.
- **Fast decision checks.** Typed yes/no/pick questions (for-me, done,
  risky, stale) from any provider, with an offline heuristic fallback.
- **Three modes.** Dry-run (plan only), Background (accessibility
  actions inside the target app, pointer never moves), Drive (real
  pointer/keyboard, separate opt-in).
- **Any distro, any desktop.** GNOME/KDE/wlroots Wayland and X11 are
  probed at runtime; missing pieces degrade gracefully and
  `swoop doctor` prints the exact install command for your package
  manager.
- **No telemetry.** Keys come from the environment or your keyring,
  never from files Swoop writes, and are scrubbed from errors.

## Try it in 60 seconds

Download `swoop-0.2.4.tar.gz` (or the `.deb`) from the
[latest release](https://github.com/kareem-g/swoop/releases/latest), or
clone the source:

```sh
git clone https://github.com/kareem-g/swoop.git && cd swoop
./install.sh          # user-local, no elevated rights, Python 3.11+
swoop doctor          # what works here + fix commands for the rest
swoop demo            # scripted offline dry-run — no key, no network
swoop gui             # the desktop app
```

From the release tarball instead: `tar xzf swoop-0.2.4.tar.gz && cd
swoop-0.2.4 && ./install.sh`.

Then give it a model:

```sh
export OPENAI_API_KEY=...        # or save the key in the GUI keyring
swoop run --dry-run --text "open the notes app and type my list" \
    --provider openai:gpt-5-mini
```

Dry-run shows every planned command and injects nothing. When you trust
it, enable **Allow Drive** in the GUI settings and use `--live`, or use
`--background --target-app Notes` to act inside one app without moving
the pointer.

## Install per distro family

The tarball + `./install.sh` route works everywhere with Python 3.11+.
System pieces (GTK, portals, capture/input tools) come from your
distro; `swoop doctor` names exactly what is missing. Typical sets:

| Family | Command |
| --- | --- |
| Debian / Ubuntu | `sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-atspi-2.0 xdg-desktop-portal libsecret-tools` |
| Fedora / RHEL | `sudo dnf install python3-gobject gtk4 libadwaita at-spi2-core xdg-desktop-portal libsecret` |
| Arch | `sudo pacman -S python-gobject gtk4 libadwaita at-spi2-core xdg-desktop-portal libsecret` |
| openSUSE | `sudo zypper install python3-gobject gtk4 libadwaita-1-0 at-spi2-core xdg-desktop-portal libsecret-tools` |
| Alpine | `sudo apk add py3-gobject3 gtk4.0 libadwaita at-spi2-core xdg-desktop-portal libsecret` |

Also in `packaging/`: a Flatpak manifest (`si.minicode.swoop.yml`,
portal-friendly permissions), `.deb` and `.rpm` build scripts/spec, an
AppImage build script, and an optional systemd user unit for the brain
(plain autostart entry works too; neither is required).

Uninstall: `./uninstall.sh` (add `--purge` to also drop settings/logs).

## The app window

One window, three tabs. **Main** holds the thinking panel inside the
app itself: current state (idle/listening/thinking/working/paused/
error/done), the streamed command lines as they dispatch, the current
target, and inline confirmation for risky actions — no separate
overlay window by default (a floating companion is an opt-in setting).
**Providers** is where you choose and link a model (below).
**Settings** holds Drive opt-in, brain auto-start, accent, and the
setup checklist.

## Models

Address models as `vendor:model`. No vendor SDKs — thin HTTP clients,
streamed responses.

| Vendor | Example | Key |
| --- | --- | --- |
| `openai` | `openai:gpt-5-mini` | `OPENAI_API_KEY` |
| `anthropic` | `anthropic:claude-sonnet-5-5` | `ANTHROPIC_API_KEY` |
| `claude-session` | `claude-session:sonnet` | none — your Claude login |
| `gemini` | `gemini:gemini-2.5-flash` | `GEMINI_API_KEY` |
| `openrouter` | `openrouter:openai/gpt-5-mini` | `OPENROUTER_API_KEY` |
| `ollama` | `ollama:qwen2.5vl` | local, none |
| `lmstudio` | `lmstudio:local-model` | local, none |
| `vllm` | `vllm:Qwen/Qwen2.5-VL-7B` | local, none |
| `openai-compatible` | `openai-compatible:my-model` | `SWOOP_COMPAT_API_KEY` |
| `muse-agent` | `muse-agent:default` | bearer token (see below) |
| `demo` | `demo:scripted` | offline scripted |

**Linking from the GUI:** open the **Providers** tab, pick a
provider from the list, choose a model preset (or type one), paste an
API key if that provider needs one (stored in the system keyring,
never in a file; hidden for session/demo/local), set a base URL where
shown, then **Link / Test** for a real check (linked ✓ / not logged
in / key rejected / unreachable) and **Use this provider** to make it
active. The decider model is selectable there too. The current
provider and link state show at the top of the window.

Base URLs override per vendor, e.g. `SWOOP_OLLAMA_BASE_URL`.
`--decider vendor:model` picks a separate (usually faster) model for
the decision checks.

### Link Claude with your session (no API key)

Already paying for Claude? Use that login instead of an API key:

1. Install Claude Code if you have not already:
   `curl -fsSL https://claude.ai/install.sh | bash`
2. Run `claude` in a terminal and log in once.
3. In Swoop, set the model to `claude-session:sonnet` (or
   `claude-session:haiku` for faster replies, `claude-session:opus`
   for the big one). No API key field to fill in.

Swoop runs the official Claude Code CLI as a subprocess and streams
its replies; the CLI owns your login session — Swoop never reads,
copies, or stores any session secret. Usage counts against your
Claude plan limits. `swoop doctor` shows whether the session is
ready, missing, or logged out. The API-key route still works too:
`anthropic:claude-sonnet-5-5` or `anthropic:claude-haiku-5-5` with
`ANTHROPIC_API_KEY`. Session models can also be the decider
(`--decider claude-session:haiku`), though each check is a CLI call,
so a small API/local decider is snappier. By default a session
planner uses local heuristic decision checks (no extra CLI call).
One warm CLI process serves a whole run, with the screenshot sent
inline — no fresh process or file-read round-trip per turn. Voice transcription uses a local whisper.cpp /
faster-whisper when present, else an OpenAI-compatible transcription
endpoint (`SWOOP_STT_BASE_URL`).

### Delegate to your Muse agent (`muse-agent`)

Not a model API — the agent itself. If you run a muse-mcp
server that exposes your Muse agent over streamable HTTP
(`muse_status` / `muse_send` /
`muse_history`), Swoop can hand it the **whole task**:

1. Open the **Providers** tab, pick **Muse (agent)**.
2. Set the **MCP endpoint** (your muse-mcp URL), paste its
   **bearer token** (keyring only, or `SWOOP_MUSE_AGENT_TOKEN`),
   and set the **thread** — `default` for the main chat, or a
   side-chat alias/id (the "model" field: `muse-agent:<thread>`).
3. **Link / Test** runs a real `muse_status` check, then
   **Use this provider**.

Honest limits, by design: `muse_send` is text-only, so there is
no screenshot-frame streaming and no per-command dispatch — Swoop
sends one delegation message and waits (up to 10 minutes,
`SWOOP_MUSE_AGENT_WAIT` to change) while the Muse agent controls
this machine with its own tools (SSH, capture, Swoop's own MCP
server, …) and replies with a summary, which Swoop shows as the
result. Swoop injects no input itself in this mode, so latency is
agent latency, not planner latency. **Dry-run refuses to
delegate** (nothing is sent — another agent's actions cannot be
previewed); Background and Drive both delegate, with the mode
named in the message. Esc/stop abandons the wait; the agent may
keep working server-side. Bring your own muse-mcp endpoint and
token — the shipped default endpoint is the author's server and
will reject your token.

## Command grammar

The planner speaks one command per line; coordinates are screenshot
pixels, mapped to screen points automatically.

```
move X Y
click X Y [left|right|middle] [xN]
double X Y
drag X1 Y1 X2 Y2
scroll X Y DX DY
type "text to type"      (\n inside the quotes = new line)
press KEY  |  press ctrl+l
hold KEY | release KEY | hold mouse | release mouse
wait MS                (up to MS; returns early when screen changes)
inspect X Y W H          zoomed crop next turn
say "..."                tell the user
note "..."               remember for later turns
task add "..." | task activate N | task done [N]
press #N | type #N "..." | focus #N    accessibility elements
open "App Name"          launch a desktop application by name
done "..."               finished, with a summary
```

## Safety

- **Dry-run is the default** in the CLI, GUI, brain and MCP. Drive is a
  separate opt-in in settings.
- **Confirmation for irreversible actions.** Send / delete / buy / pay /
  submit-like steps pop a confirmation pill with a countdown that
  defaults to Cancel.
- **Esc twice within a second stops everything** and releases held
  keys/buttons. CLI `--live` refuses to start without a working
  Esc-Esc listener.
- **Blocked means hand over.** Sign-in, identity verification,
  captcha, password or payment walls end the run with a plain
  "Blocked — needs you" summary instead of retrying around them.
  Runs also have a budget (default 180s / 40 actions,
  `--timeout` / `--max-actions`) and a repeat guard, so a looping
  planner stops with a report instead of hanging.
- **Your input wins.** Moving the mouse yourself pauses Drive/Dry-run
  (takeover).
- **Coordinates are sanity-checked** against the frame; accessibility
  elements are re-verified before acting and refused if they changed;
  password field values are never read.
- **Keys stay secret.** Environment or Secret Service only; never
  written to files or logs; scrubbed from error messages. No telemetry.

## CLI

```
swoop doctor                       checks + exact fix commands
swoop demo                         offline scripted dry-run
swoop gui                          desktop app
swoop run --text "..." [--dry-run|--background|--live]
swoop run --voice                  microphone (push-to-talk in GUI)
swoop run --voice-file note.wav
swoop serve                        local WebSocket brain (127.0.0.1)
swoop mcp                          MCP server over stdio
swoop mcp --http                   MCP over HTTP (SWOOP_MCP_TOKEN req.)
swoop replay [runs/]               six-clock timing table for a run
swoop bench                        capture + provider latency
swoop capture [--out frame.png]    one frame, stats printed
```

Every action logs six clocks (observation / transport / inference /
dispatch / app response / feedback) to local JSONL under
`~/.local/share/swoop/runs/`; `swoop replay` prints the table.

MCP tools: `swoop_observe`, `swoop_run_task`, `swoop_task_status`,
`swoop_tasks`, `swoop_act`, `swoop_decide`, `swoop_point` (only with
`SWOOP_MCP_POINTER=1`), `swoop_stop`, `swoop_set_mode` — same safety
gate as everything else; risky actions are refused over MCP and must be
confirmed in the GUI.

## Compatibility

| Environment | Capture | Input | Overlay / tray | Notes |
| --- | --- | --- | --- | --- |
| GNOME Wayland | Mutter ScreenCast + PipeWire | Mutter RemoteDesktop (portal fallback) | window / AppIndicator if present | capture permission permanent — no prompt ever |
| KDE Plasma Wayland | portal ScreenCast | portal RemoteDesktop | layer-shell if present / tray | approve once; persistent restore token after that |
| Sway / Hyprland (wlroots) | grim | ydotool (uinput) | layer-shell | needs ydotoold + input group |
| X11 (any desktop) | mss / scrot / import | xdotool | always-on-top window | global Ctrl+Space grab |
| Headless | — | — | — | CLI, brain, MCP, demo, doctor all work |

Audio: PipeWire, then PulseAudio, then ALSA. GUI: GTK4 + libadwaita
preferred, GTK3 fallback, zero GUI deps for CLI/brain/MCP.

Verified on real hardware 2026-12-15: Ubuntu 24.04, GNOME Wayland,
dual display — install, `doctor`, `demo`, frame capture, the
GUI + companion windows, and a live Drive task end to end (planner
opened Text Editor, created a new document, typed a grocery list;
done verified against a fresh frame). Multi-monitor desktops can
limit capture to one monitor with `SWOOP_CAPTURE_CROP=x,y,w,h`.
Other rows are covered by backend-selection tests.

## FAQ

**It asks for screen-share permission.** On GNOME it should not:
capture uses Mutter ScreenCast directly, so permission is permanent
with no prompt at all. On other Wayland desktops, capture uses the
portal ScreenCast interface with a persistent restore token — approve
once ever, and Swoop saves the token (0600, in its state directory)
so restarts and settings saves never ask again. `swoop doctor`
reports the state: look for `capture permission: permanent` or
`persistent`. The capture backend can also be pinned in
GUI Settings ("Screen capture"); `auto` is the permanent path.

**Drive does nothing.** Drive is off until you enable *Allow Drive* in
settings, and on Wayland it needs the portal consent above (or ydotool
with `/dev/uinput` access — `swoop doctor` explains in plain words).

**Can it act without moving my mouse?** Yes: Background mode uses
accessibility actions inside the target app. It only works where apps
expose accessibility, and Swoop says so instead of faking it.

**Where do screenshots go?** To the model you configured, as part of
each turn — nowhere else. `--exclude-app NAME` blanks frames while
that app is in front. Run logs stay on your disk.

**Fully local?** Point it at Ollama / LM Studio / vLLM and a local
whisper; nothing leaves the machine.

## Development

```sh
python3 -m unittest discover -s tests   # offline, no key/display
python3 tools/make_assets.py            # redraw icon + intro frames
```

## License

MIT — see [LICENSE](LICENSE).
