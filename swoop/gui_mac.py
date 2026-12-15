"""macOS GUI: a small Tkinter window (no GTK on macOS).

Entry + Go/Stop + mode (dry-run / Drive -- Background does not
exist on macOS) + log + provider. The agent runs in a worker
thread; events come back through a queue polled with `after`, so
Tk only ever runs on the main thread. Risky-action confirmation is
a real dialog; it auto-declines after 60s. Esc twice (while this
window is focused) or the Stop button stops a run.

Tkinter is imported inside main() so this module imports cleanly
headless and on Linux (tests, `swoop doctor` import checks).
"""
from __future__ import annotations

import queue
import threading

MODES = ("dry-run", "drive")  # no Background on macOS (no AT-SPI)
MODE_LABELS = {"dry-run": "Dry-run (plan only)",
               "drive": "Drive (real pointer/keyboard)"}


def format_event(kind: str, payload: dict) -> str:
    """One log line for an agent event; '' for events not shown."""
    if kind == "say":
        return f"swoop: {payload.get('text', '')}"
    if kind == "command":
        return f"  -> {payload.get('command', '')}"
    if kind == "blocked":
        return (f"  !! blocked {payload.get('command', '')}: "
                f"{payload.get('reason', '')}")
    if kind == "error":
        return (f"  !! {payload.get('command', '')}: "
                f"{payload.get('error', '')}")
    if kind == "state":
        state = payload.get("state", "")
        summary = payload.get("summary", "")
        if summary:
            return f"swoop: {summary}"
        return f"[{state}]" if state else ""
    if kind == "confirm":
        return (f"  ? risky: {payload.get('command', '')} "
                f"({payload.get('reason', '')})")
    return ""


def main() -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception as exc:
        print(f"Swoop GUI needs Tkinter, which this Python lacks "
              f"({exc}). Use a Python build with Tk (python.org "
              "installer, or `brew install python-tk`), or use the "
              "CLI: swoop doctor / swoop demo / swoop run.")
        return 1

    from .agent import build_agent
    from .config import Settings, config_dir
    from .safety import StopControl

    settings = Settings.load()
    events: queue.Queue = queue.Queue()
    control = StopControl()
    running = {"on": False}

    root = tk.Tk()
    root.title("Swoop — Talk, it clicks.")
    root.geometry("560x540")
    root.minsize(440, 420)

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(5, weight=1)

    provider_var = tk.StringVar(value=settings.provider)
    ttk.Label(frame, text="Provider (vendor:model)").grid(
        row=0, column=0, sticky="w")
    ttk.Entry(frame, textvariable=provider_var).grid(
        row=1, column=0, sticky="ew", pady=(2, 10))

    ttk.Label(frame, text="What should Swoop do?").grid(
        row=2, column=0, sticky="w")
    entry = ttk.Entry(frame)
    entry.grid(row=3, column=0, sticky="ew", pady=(2, 10))
    entry.focus_set()

    controls = ttk.Frame(frame)
    controls.grid(row=4, column=0, sticky="ew", pady=(0, 10))
    mode_var = tk.StringVar(
        value=MODE_LABELS["drive" if settings.mode == "drive"
                          else "dry-run"])
    mode_box = ttk.Combobox(
        controls, textvariable=mode_var, state="readonly", width=34,
        values=[MODE_LABELS[m] for m in MODES])
    mode_box.pack(side="left")
    allow_drive = tk.BooleanVar(value=settings.allow_drive)
    ttk.Checkbutton(controls, text="Allow Drive",
                    variable=allow_drive).pack(side="left", padx=10)
    go_button = ttk.Button(controls, text="Go")
    go_button.pack(side="right")
    stop_button = ttk.Button(controls, text="Stop", state="disabled")
    stop_button.pack(side="right", padx=(0, 8))

    log = tk.Text(frame, wrap="word", state="disabled", height=16)
    log.grid(row=5, column=0, sticky="nsew")
    scrollbar = ttk.Scrollbar(frame, orient="vertical",
                              command=log.yview)
    scrollbar.grid(row=5, column=1, sticky="ns")
    log.configure(yscrollcommand=scrollbar.set)

    status_var = tk.StringVar(
        value=f"idle — provider {settings.provider}; settings in "
              f"{config_dir() / 'config.json'}")
    ttk.Label(frame, textvariable=status_var).grid(
        row=6, column=0, sticky="w", pady=(10, 0))

    def append_log(line: str) -> None:
        if not line:
            return
        log.configure(state="normal")
        log.insert("end", line + "\n")
        log.see("end")
        log.configure(state="disabled")

    def confirm(cmd, risk) -> bool:
        # Called from the worker thread: hand the dialog to the
        # main thread and wait. Auto-decline after 60s.
        done = threading.Event()
        answer = {"ok": False}
        events.put(("confirm_dialog", cmd.raw, risk.reason,
                    done, answer))
        done.wait(timeout=60)
        return bool(answer["ok"])

    def worker(request: str, mode: str) -> None:
        try:
            agent = build_agent(
                settings, mode, confirm,
                on_event=lambda kind, payload: events.put(
                    ("event", kind, payload)),
                provider_text=provider_var.get().strip() or None,
                control=control)
            state = agent.run(request)
            events.put(("finished",
                        f"{'Done' if state.done else 'Stopped'}: "
                        f"{state.summary}"))
        except Exception as exc:
            events.put(("finished", f"error: {exc}"))

    def go(_event=None) -> None:
        if running["on"]:
            return
        request = entry.get().strip()
        if not request:
            append_log("Type a request first.")
            return
        mode = ("drive" if mode_var.get() == MODE_LABELS["drive"]
                else "dry-run")
        settings.provider = provider_var.get().strip() \
            or settings.provider
        settings.mode = mode
        settings.allow_drive = bool(allow_drive.get())
        settings.save()
        if mode == "drive" and not settings.allow_drive:
            append_log("Drive is off. Tick 'Allow Drive' first — "
                       "real pointer/keyboard control is a "
                       "separate opt-in.")
            return
        nonlocal_control_reset()
        running["on"] = True
        go_button.configure(state="disabled")
        stop_button.configure(state="normal")
        status_var.set(f"running ({mode}) — provider "
                       f"{settings.provider}; Esc twice or Stop "
                       "to stop")
        append_log(f"> {request}  [{mode}]")
        threading.Thread(target=worker, args=(request, mode),
                         daemon=True, name="swoop-mac-gui").start()

    def nonlocal_control_reset() -> None:
        nonlocal control
        control = StopControl()

    def stop(_event=None) -> None:
        control.request_stop("stopped by user")
        append_log("Stop requested.")

    def on_escape(_event=None) -> None:
        if control.note_escape():
            append_log("Esc pressed twice — stopping.")

    def poll() -> None:
        try:
            while True:
                item = events.get_nowait()
                if item[0] == "event":
                    append_log(format_event(item[1], item[2]))
                elif item[0] == "confirm_dialog":
                    _tag, raw, reason, done, answer = item
                    answer["ok"] = messagebox.askyesno(
                        "Risky action",
                        f"Run this?\n\n{raw}\n\n{reason}")
                    done.set()
                elif item[0] == "finished":
                    append_log(item[1])
                    running["on"] = False
                    go_button.configure(state="normal")
                    stop_button.configure(state="disabled")
                    status_var.set(
                        f"idle — provider {settings.provider}")
        except queue.Empty:
            pass
        root.after(80, poll)

    go_button.configure(command=go)
    stop_button.configure(command=stop)
    entry.bind("<Return>", go)
    root.bind("<Escape>", on_escape)
    append_log("Swoop on macOS: Dry-run plans only; Drive clicks "
               "for real (needs Screen Recording + Accessibility "
               "— run `swoop doctor`). Background mode is "
               "unavailable on macOS.")
    root.after(80, poll)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
