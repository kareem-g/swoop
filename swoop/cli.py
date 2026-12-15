"""Command line: swoop doctor|demo|run|serve|mcp|replay|bench|gui|
setup-muse.

Dry-run is the default everywhere. --live (Drive) needs the settings
opt-in, a working Esc-Esc stop, and confirms risky actions.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .config import Settings, runs_dir


def _print_event(kind: str, payload: dict) -> None:
    # flush=True everywhere: piped output must stream live, and a
    # killed run must not lose the events it already produced.
    if kind == "say":
        print(f"swoop: {payload.get('text', '')}", flush=True)
    elif kind == "command":
        print(f"  -> {payload.get('command', '')}", flush=True)
    elif kind == "blocked":
        print(f"  !! blocked {payload.get('command', '')}: "
              f"{payload.get('reason', '')}", flush=True)
    elif kind == "error":
        print(f"  !! {payload.get('command', '')}: "
              f"{payload.get('error', '')}", flush=True)
    elif kind == "state" and payload.get("state") in ("paused", "done",
                                                      "idle"):
        if payload.get("summary"):
            print(f"swoop: {payload.get('summary', '')}", flush=True)


def _cli_confirm(cmd, risk) -> bool:
    print(f"\nRisky action: {cmd.raw}  ({risk.reason})")
    try:
        answer = input("Run it? [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _run_agent(request: str, mode: str, provider: str | None,
               decider: str | None, synthetic: bool = False,
               max_seconds: float | None = None,
               max_actions: int | None = None) -> int:
    from .agent import build_agent
    from .safety import EscListener, StopControl

    settings = Settings.load()
    if max_seconds:
        settings.max_run_seconds = max_seconds
    if max_actions:
        settings.max_actions = max_actions
    if mode == "drive":
        if not settings.allow_drive:
            print("Drive is off. Enable 'Allow Drive' in `swoop gui` "
                  "settings first — real pointer/keyboard control is a "
                  "separate opt-in.", file=sys.stderr, flush=True)
            return 2
        control = StopControl()
        esc = EscListener(control)
        if not esc.start():
            from . import mac
            need = ("pynput in the venv plus Accessibility/Input "
                    "Monitoring permission" if mac.is_macos() else
                    "evdev with /dev/input readable, or pynput")
            print("Refusing --live: no global Esc-Esc stop available "
                  f"(need {need}; the GUI provides its own Esc-Esc). "
                  "Run `swoop doctor`.", file=sys.stderr)
            return 2
        print("LIVE Drive mode. Esc twice stops everything.", flush=True)
    else:
        control = StopControl()
        esc = None
    agent = build_agent(settings, mode, _cli_confirm, _print_event,
                        provider_text=provider, decider_text=decider,
                        synthetic=synthetic, control=control)
    try:
        state = agent.run(request)
    finally:
        if esc is not None:
            esc.stop()
    print(f"\n{'Done' if state.done else 'Stopped'}: {state.summary}", flush=True)
    return 0 if state.done else 1


def cmd_doctor(_args) -> int:
    from .doctor import doctor_text
    print(doctor_text())
    return 0


def cmd_demo(_args) -> int:
    print("Swoop demo — scripted, offline, dry-run. Nothing is clicked.\n", flush=True)
    return _run_agent("Type my grocery list into the notes app",
                      mode="dry-run", provider="demo:scripted",
                      decider=None, synthetic=True)


def cmd_run(args) -> int:
    settings = Settings.load()
    if args.live:
        mode = "drive"
    elif args.background:
        mode = "background"
    elif args.dry_run:
        mode = "dry-run"
    else:
        mode = settings.mode if settings.mode != "drive" else "dry-run"
    if mode == "background":
        from . import mac
        if mac.is_macos():
            print(mac.BACKGROUND_UNAVAILABLE, file=sys.stderr,
                  flush=True)
            return 2
    if args.exclude_app:
        settings.exclude_apps = args.exclude_app
        settings.save()
    if args.target_app:
        settings.target_app = args.target_app
        settings.save()

    request = args.text or ""
    if args.voice_file:
        from .voice import transcribe
        print(f"Transcribing {args.voice_file} ...", flush=True)
        request = transcribe(args.voice_file)
        print(f"heard: {request}", flush=True)
    elif args.voice:
        from .backends import choose_backends, probe_env
        from .decider import Decider
        from .providers import Provider, ProviderSpec
        from .voice import record_seconds, transcribe
        choice = choose_backends(probe_env(), capture_pref=Settings.load().capture_backend)
        seconds = args.voice_seconds
        print(f"Listening for {seconds:.0f}s — speak now ...", flush=True)
        wav = record_seconds(choice.audio, seconds)
        request = transcribe(wav)
        print(f"heard: {request}", flush=True)
        try:
            provider = Provider(ProviderSpec.parse(
                args.provider or settings.provider))
        except Exception:
            provider = None
        decider = Decider(provider)
        _for_me = decider.ask("for_me", request).answer
        _complete = decider.ask("complete", request).answer \
            if _for_me else False
        if provider is not None:
            provider.close()
        if not _for_me:
            print("That did not sound addressed to Swoop; not acting.", flush=True)
            return 0
        if not _complete:
            print("That sounded cut off; say it again in full.", flush=True)
            return 0
    if not request:
        print("Nothing to do: pass --text, --voice, or --voice-file.",
              file=sys.stderr, flush=True)
        return 2
    return _run_agent(request, mode=mode, provider=args.provider,
                      decider=args.decider,
                      max_seconds=getattr(args, "timeout", None),
                      max_actions=getattr(args, "max_actions", None))


def cmd_serve(args) -> int:
    from .brain import BrainServer
    BrainServer(port=args.port).serve_forever()
    return 0


def cmd_mcp(args) -> int:
    from . import mcp
    if args.http:
        return mcp.serve_http(port=args.port)
    return mcp.serve_stdio()


def cmd_replay(args) -> int:
    from .timing import load_run, replay_table
    path = Path(args.path)
    if path.is_dir():
        runs = sorted(path.glob("*.jsonl"))
        if not runs:
            print(f"no run logs in {path}", flush=True)
            return 1
        path = runs[-1]
    print(replay_table(load_run(path)))
    return 0


def cmd_bench(args) -> int:
    from .backends import choose_backends, probe_env
    from .providers import Provider, ProviderSpec, Turn
    from .screen import Screen, synthetic_frame

    choice = choose_backends(probe_env(), capture_pref=Settings.load().capture_backend)
    print(f"capture backend: {choice.capture} ({choice.capture_why})")
    if choice.capture != "none":
        screen = Screen(choice.capture)
        times = []
        for _ in range(args.rounds):
            started = time.monotonic()
            frame = screen.capture()
            times.append((time.monotonic() - started) * 1000)
            print(f"  frame {frame.width}x{frame.height} "
                  f"{frame.size_kb:.0f} KB in {times[-1]:.0f} ms"
                  + (" (masked)" if frame.masked else ""))
        print(f"capture avg {sum(times) / len(times):.0f} ms")
    else:
        frame = synthetic_frame()
        print(f"  synthetic frame {frame.width}x{frame.height} "
              f"{frame.size_kb:.0f} KB (no real backend here)")
    settings = Settings.load()
    spec_text = args.provider or settings.provider
    provider = Provider(ProviderSpec.parse(spec_text))
    print(f"provider: {spec_text}", flush=True)
    started = time.monotonic()
    first = None
    chars = 0
    for chunk in provider.stream(Turn(
            system="Reply with exactly: say \"bench\"",
            user_text="bench")):
        if first is None:
            first = (time.monotonic() - started) * 1000
        chars += len(chunk)
    total = (time.monotonic() - started) * 1000
    print(f"provider first chunk {first:.0f} ms, full reply "
          f"{total:.0f} ms ({chars} chars)")
    provider.close()
    return 0


def cmd_setup_muse(args) -> int:
    """Install local muse-mcp, check login, configure + test."""
    from .muse_setup import setup_muse_agent
    print("Setting up the Muse agent locally (muse-mcp over "
          "stdio; no remote endpoint, no token) ...", flush=True)
    result = setup_muse_agent(
        progress_cb=lambda text: print(f"  {text}", flush=True),
        thread=getattr(args, "thread", None) or None,
        update=bool(getattr(args, "update", False)))
    print(flush=True)
    if result.ok:
        print(f"Done: {result.message}", flush=True)
        print("Try it: swoop run --background --text \"...\" "
              "(dry-run refuses to delegate).", flush=True)
        return 0
    if result.needs_auth:
        print(f"Almost there: {result.message}", flush=True)
        print("Next steps (only you can do these):", flush=True)
        for index, step in enumerate(result.next_steps, 1):
            print(f"  {index}. {step}", flush=True)
        return 1
    print(f"swoop: {result.message}", file=sys.stderr, flush=True)
    return 1


def cmd_gui(_args) -> int:
    from . import mac
    if mac.is_macos():
        from .gui_mac import main as gui_main
    else:
        from .gui import main as gui_main
    return gui_main()


def cmd_capture(args) -> int:
    """Save one frame (doctor/debug helper); prints stats only by default."""
    from .backends import choose_backends, probe_env
    from .screen import Screen
    choice = choose_backends(probe_env(), capture_pref=Settings.load().capture_backend)
    if choice.capture == "none":
        print("no capture backend; run `swoop doctor`", file=sys.stderr, flush=True)
        return 1
    from .screen import CaptureError
    try:
        frame = Screen(choice.capture).capture()
    except CaptureError as exc:
        print(f"swoop: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"captured {frame.width}x{frame.height} "
          f"{frame.size_kb:.1f} KB via {frame.backend}"
          + (" (masked)" if frame.masked else ""))
    if args.out:
        Path(args.out).write_bytes(frame.png)
        print(f"saved to {args.out}", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swoop",
        description="Swoop — Talk, it clicks. Voice+screen agent "
                    "for Linux and macOS. Dry-run is the default.")
    parser.add_argument("--version", action="version",
                        version=f"swoop {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("doctor", help="check what works here + fix commands")
    setup_muse = sub.add_parser(
        "setup-muse",
        help="install muse-mcp locally, check your Muse login, "
             "configure muse-agent over stdio (no token)")
    setup_muse.add_argument(
        "--thread", default="",
        help="Muse thread alias/id to keep (default: preserve "
             "the configured thread, else the main chat)")
    setup_muse.add_argument(
        "--update", action="store_true",
        help="re-run the muse-mcp install to upgrade it")
    sub.add_parser("demo", help="scripted offline dry-run (no key/network)")
    sub.add_parser("gui", help="open the desktop app")

    run = sub.add_parser("run", help="run one task")
    run.add_argument("--text", default="")
    run.add_argument("--voice", action="store_true",
                     help="record from the microphone")
    run.add_argument("--voice-seconds", type=float, default=6.0)
    run.add_argument("--voice-file", default="",
                     help="transcribe this wav file instead")
    group = run.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--background", action="store_true",
                       help="AT-SPI actions inside the target app "
                            "(Linux only; unavailable on macOS)")
    group.add_argument("--live", action="store_true",
                       help="Drive: real pointer/keyboard (opt-in)")
    run.add_argument("--provider", default=None,
                     help="vendor:model, e.g. openai:gpt-5-mini")
    run.add_argument("--decider", default=None)
    run.add_argument("--target-app", default="")
    run.add_argument("--timeout", type=float, default=None,
                     help="overall run budget in seconds (default 180)")
    run.add_argument("--max-actions", type=int, default=None,
                     help="overall action budget (default 40)")
    run.add_argument("--exclude-app", action="append", default=[],
                     help="blank frames while this app is in front")

    serve = sub.add_parser("serve", help="local WebSocket brain server")
    serve.add_argument("--port", type=int, default=8765)

    mcp_cmd = sub.add_parser("mcp", help="MCP server (stdio; --http needs "
                                         "SWOOP_MCP_TOKEN)")
    mcp_cmd.add_argument("--http", action="store_true")
    mcp_cmd.add_argument("--port", type=int, default=8766)

    replay = sub.add_parser("replay", help="timing table for a run log")
    replay.add_argument("path", nargs="?", default=str(runs_dir()))

    bench = sub.add_parser("bench", help="capture + provider latency")
    bench.add_argument("--rounds", type=int, default=3)
    bench.add_argument("--provider", default=None)

    capture = sub.add_parser("capture", help="capture one frame, print stats")
    capture.add_argument("--out", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Line-buffer even when piped/redirected: a killed run must not
    # lose every event it already produced.
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {"doctor": cmd_doctor, "demo": cmd_demo,
                "setup-muse": cmd_setup_muse, "run": cmd_run,
                "serve": cmd_serve, "mcp": cmd_mcp, "replay": cmd_replay,
                "bench": cmd_bench, "gui": cmd_gui, "capture": cmd_capture}
    if args.command not in handlers:
        parser.print_help()
        return 0
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        print("\ninterrupted", flush=True)
        return 130
    except Exception as exc:
        from .providers import ProviderError
        if isinstance(exc, ProviderError):
            print(f"swoop: {exc}", file=sys.stderr, flush=True)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
