"""The agent loop: observe -> plan (streamed) -> gate -> act -> repeat.

One command per line is dispatched as soon as its line completes, while
the model is still writing the next. Risk assessment overlaps streaming:
each line is assessed the moment it lands. User input pauses Drive and
Dry-run (takeover); Esc-Esc stops and releases held input.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from . import atspi
from .config import Settings, runs_dir
from .decider import Decider
from .executor import Executor, pointer_position
from .grammar import GRAMMAR_HELP, Command, LineSplitter, ParseError, parse_line
from .providers import Provider, ProviderSpec, Turn
from .safety import Risk, StopControl, assess
from .screen import Frame, Screen, crop, synthetic_frame
from .timing import ActionTiming, RunLog

SYSTEM_PROMPT = """You are Swoop, a careful desktop agent on Linux.
The user talks, you click. Each turn you get a fresh screenshot and the
state of the task. Work in small, verifiable steps. If unsure, inspect
or say so instead of guessing. Never type passwords. Stop and ask
(say ...) before anything irreversible unless the user explicitly asked
for that exact action.

To open an app that is not already open, use: open "App Name", then
wait 1500, then look at the next screenshot. Never click a corner or
dock icon hoping for a launcher, and never search overview by typing
(it opens files). NEVER type into an
existing document or file: after opening an editor, ALWAYS press
ctrl+n for a new empty document before typing anything, verify the
new document is empty in the next screenshot, and only then type.
Type the list exactly once; if done is rejected, fix what the
verifier note says instead of typing the list again. Keep each turn
short (at most ~12 commands) so you can verify with a fresh screenshot.
For a list, type it in ONE type command with \n between items (about
8-12 items with quantities is plenty), then done on the next turn once
you see it. When the task is visibly complete in the screenshot, reply
done "..." and nothing else. Do not repeat a step that already worked.

""" + GRAMMAR_HELP


@dataclass
class Task:
    title: str
    status: str = "pending"     # pending | active | done


@dataclass
class AgentState:
    request: str = ""
    notes: list = field(default_factory=list)
    tasks: list = field(default_factory=list)
    history: list = field(default_factory=list)   # [(role, text)]
    summary: str = ""
    done: bool = False


# confirm(cmd, risk) -> True to proceed. Events: on_event(kind, payload)
ConfirmFn = Callable[[Command, Risk], bool]
EventFn = Callable[[str, dict], None]


class Agent:
    def __init__(self, settings: Settings, provider: Provider,
                 decider: Decider, executor: Executor,
                 screen: Screen | None, control: StopControl,
                 confirm: ConfirmFn, on_event: EventFn | None = None,
                 synthetic: bool = False) -> None:
        self.settings = settings
        self.provider = provider
        self.decider = decider
        self.executor = executor
        self.screen = screen
        self.control = control
        self.confirm = confirm
        self.on_event = on_event or (lambda kind, payload: None)
        self.synthetic = synthetic
        self.state = AgentState()
        self._inspect_crop: bytes | None = None
        self._last_pointer: tuple | None = None

    # -------------------------------------------------------------- helpers
    def _emit(self, kind: str, **payload) -> None:
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def _observe(self) -> tuple[Frame, float]:
        started = time.monotonic()
        if self.synthetic or self.screen is None:
            frame = synthetic_frame()
        else:
            frame = self.screen.capture()
        self.executor.frame_size = (frame.width, frame.height)
        self.executor.frame_origin = frame.origin
        if frame.displays:
            _x, _y, w, h = frame.displays[0]
            self.executor.display_size = (w, h)
        return frame, (time.monotonic() - started) * 1000

    def _elements(self) -> list:
        if self.synthetic:
            return []
        try:
            return atspi.list_elements(self.settings.target_app)
        except Exception:
            return []

    def _user_took_over(self) -> bool:
        """Pointer moved somewhere we did not put it -> user is driving."""
        pos = pointer_position(self.executor.backend)
        if pos is None:
            return False
        expected = self.executor.last_point or self._last_pointer
        self._last_pointer = pos
        if expected is None:
            return False
        return abs(pos[0] - expected[0]) > 6 or abs(pos[1] - expected[1]) > 6

    # ------------------------------------------------------------------ run
    def run(self, request: str) -> AgentState:
        self.state.request = request
        log = RunLog(runs_dir(), request=request,
                     provider=str(self.provider.spec),
                     mode=self.executor.mode)
        self._emit("state", state="thinking", request=request)
        try:
            for turn_no in range(1, self.settings.max_turns + 1):
                if self.control.stopped:
                    self.state.summary = self.control.reason
                    break
                if not self.control.wait_if_paused():
                    self.state.summary = self.control.reason
                    break
                finished = self._turn(turn_no, log)
                if finished or self.state.done:
                    break
            else:
                self.state.summary = (
                    f"stopped after {self.settings.max_turns} turns "
                    "without a done command")
        finally:
            self.executor.release_all()
            log.finish(self.state.summary or "finished")
            self._emit("state", state="done" if self.state.done else "idle",
                       summary=self.state.summary,
                       run_log=str(log.path))
        return self.state

    def _turn(self, turn_no: int, log: RunLog) -> bool:
        frame, observation_ms = self._observe()
        elements = self._elements()
        self.executor.elements = elements
        image = self._inspect_crop or frame.png
        self._inspect_crop = None

        context_lines = [f"User request: {self.state.request}",
                         f"Mode: {self.executor.mode}",
                         f"Frame: {frame.width}x{frame.height} "
                         f"captured {time.strftime('%H:%M:%S', time.localtime(frame.captured_at))}"
                         + (" (masked: excluded app in front)"
                            if frame.masked else "")]
        if self.state.tasks:
            context_lines.append("Tasks:")
            for i, task in enumerate(self.state.tasks, 1):
                context_lines.append(f"  {i}. [{task.status}] {task.title}")
        if self.state.notes:
            context_lines.append("Notes: " + " | ".join(self.state.notes[-6:]))
        if self.executor.mode == "background":
            context_lines.append(
                "Background mode: the pointer never moves. Use ONLY "
                "press #N / type #N \"...\" / focus #N from the element "
                "list below (plus say/note/done/wait). To open an app, "
                "press the \"Show Apps\" element, then next turn press "
                "the app's icon element. Plain click/type/press-key "
                "commands will be refused.")
        if elements:
            dw, dh = self.executor.display_size
            sx = frame.width / dw if dw else 1.0
            sy = frame.height / dh if dh else 1.0
            context_lines.append(
                f"Accessibility elements in {self.settings.target_app or 'focused app'} "
                "(coordinates are screenshot pixels):")
            context_lines.extend(
                "  " + el.label(sx, sy, frame.origin[0], frame.origin[1])
                for el in elements)
        user_text = "\n".join(context_lines)

        turn = Turn(system=SYSTEM_PROMPT, user_text=user_text,
                    image_png=image, history=self.state.history[-8:])
        splitter = LineSplitter()
        produced: list[str] = []
        stream_started = time.monotonic()
        last_line_at = stream_started
        finished = False

        def handle(line: str) -> bool:
            nonlocal last_line_at
            now = time.monotonic()
            inference_ms = (now - last_line_at) * 1000
            last_line_at = now
            return self._handle_line(
                line, turn_no, log, frame, observation_ms,
                self.provider.last_transport_ms, inference_ms, produced)

        cap = max(1, self.settings.max_commands_per_turn)
        for chunk in self.provider.stream(turn):
            if self.control.stopped:
                break
            for line in splitter.feed(chunk):
                if handle(line):
                    finished = True
                if len(produced) >= 3 and \
                        produced[-1] == produced[-2] == produced[-3]:
                    self.state.notes.append(
                        "same command 3x in a row; re-observing")
                    break
                if len(produced) >= cap:
                    # Endless-turn guard: stop consuming this reply and
                    # re-observe with a fresh screenshot next turn.
                    self.state.notes.append(
                        f"turn cut at {cap} commands; re-observing")
                    break
            if finished or len(produced) >= cap:
                break
        if not finished:
            for line in splitter.flush():
                if handle(line):
                    finished = True
        self.state.history.append(("user", user_text))
        self.state.history.append(("assistant", "\n".join(produced)))
        return finished

    def _handle_line(self, line: str, turn_no: int, log: RunLog,
                     frame: Frame, observation_ms: float,
                     transport_ms: float, inference_ms: float,
                     produced: list[str]) -> bool:
        try:
            cmd = parse_line(line)
        except ParseError as exc:
            self._emit("parse_error", line=line, error=str(exc))
            return False
        if cmd is None:
            return False
        produced.append(cmd.raw)
        timing = ActionTiming(command=cmd.raw, turn=turn_no,
                              observation_ms=observation_ms,
                              transport_ms=transport_ms,
                              inference_ms=inference_ms)

        # Takeover check before injecting anything.
        if self.executor.mode in ("drive", "dry-run") and \
                cmd.verb not in ("say", "note", "done") and \
                self._user_took_over():
            self.control.pause()
            self._emit("state", state="paused",
                       summary="You took over — paused. Resume when ready.")
            timing.outcome = "blocked"
            timing.note = "user takeover"
            log.action(timing)
            if not self.control.wait_if_paused():
                return True

        # Safety gate (assessed as the line lands, overlapping streaming).
        dispatch_started = time.monotonic()
        element_label = ""
        if cmd.verb in ("press_elem", "focus_elem", "type_elem"):
            el = next((e for e in self.executor.elements
                       if e.index == int(cmd.args[0])), None)
            element_label = el.name if el else ""
        context_text = " ".join([self.state.request, *self.state.notes,
                                 *[t.title for t in self.state.tasks]])
        risk = assess(cmd, context_text=context_text,
                      frame_size=(frame.width, frame.height),
                      element_label=element_label)
        if risk.level == "block":
            timing.outcome = "blocked"
            timing.note = risk.reason
            timing.dispatch_ms = (time.monotonic() - dispatch_started) * 1000
            log.action(timing)
            self._emit("blocked", command=cmd.raw, reason=risk.reason)
            self.state.notes.append(f"blocked: {cmd.raw} ({risk.reason})")
            return False
        if risk.level == "confirm" and self.executor.mode != "dry-run":
            self._emit("confirm", command=cmd.raw, reason=risk.reason)
            if not self.confirm(cmd, risk):
                timing.outcome = "declined"
                timing.note = risk.reason
                timing.dispatch_ms = (time.monotonic() - dispatch_started) * 1000
                log.action(timing)
                self.state.notes.append(
                    f"user declined: {cmd.raw} ({risk.reason})")
                return False
        timing.dispatch_ms = (time.monotonic() - dispatch_started) * 1000

        # Bookkeeping verbs.
        if cmd.verb == "note":
            self.state.notes.append(str(cmd.args[0]))
        elif cmd.verb == "task_add":
            self.state.tasks.append(Task(str(cmd.args[0])))
        elif cmd.verb == "task_activate":
            idx = int(cmd.args[0]) - 1
            for i, task in enumerate(self.state.tasks):
                task.status = "active" if i == idx else (
                    "done" if task.status == "done" else "pending")
        elif cmd.verb == "task_done":
            idx = int(cmd.args[0]) - 1
            if 0 <= idx < len(self.state.tasks):
                self.state.tasks[idx].status = "done"
            else:
                for task in self.state.tasks:
                    if task.status == "active":
                        task.status = "done"
        elif cmd.verb == "inspect":
            x, y, w, h = (int(v) for v in cmd.args[:4])
            self._inspect_crop = crop(frame.png, x, y, w, h)
        elif cmd.verb == "say":
            self._emit("say", text=str(cmd.args[0]))

        # Execute.
        point = (self.executor.map_point(*cmd.point)
                 if cmd.point is not None else None)
        self._emit("command", command=cmd.raw, mode=self.executor.mode,
                   point=list(point) if point else None)
        app_started = time.monotonic()
        result = self.executor.execute(cmd)
        timing.app_response_ms = (time.monotonic() - app_started) * 1000
        timing.outcome = ("dry-run" if self.executor.mode == "dry-run"
                          else "ok" if result.ok else "error")
        timing.note = result.detail
        if not result.ok:
            self.state.notes.append(f"failed: {cmd.raw} ({result.detail})")
            self._emit("error", command=cmd.raw, error=result.detail)

        # Feedback clock: how long until the screen settles/changes.
        feedback_started = time.monotonic()
        if self.screen is not None and not self.synthetic and result.injected:
            deadline = feedback_started + 1.5
            while time.monotonic() < deadline:
                try:
                    if self.screen.capture_if_changed() is not None:
                        break
                except Exception:
                    break
                time.sleep(0.08)
        timing.feedback_ms = (time.monotonic() - feedback_started) * 1000
        log.action(timing)

        if cmd.verb == "done":
            if self.executor.mode != "dry-run" and not self.synthetic \
                    and self.screen is not None:
                try:
                    fresh = self.screen.capture()
                    verdict = self.decider.ask(
                        "done",
                        f"Request: {self.state.request}\n"
                        f"Claimed summary: {cmd.args[0]}\n"
                        "Look at the screenshot: is the requested result "
                        "actually visible and complete (not typed into a "
                        "wrong app or an existing file)?",
                        image_png=fresh.png)
                    if not verdict.answer:
                        self.state.notes.append(
                            "done rejected by verifier: result not "
                            "visible in a new empty document; press "
                            "ctrl+n, type the list once there, then done")
                        self._emit("state", state="working",
                                   summary="not verified done yet")
                        return False
                except Exception:
                    pass
            self.state.done = True
            self.state.summary = str(cmd.args[0]) or "Done."
            return True
        return False


def build_agent(settings: Settings, mode: str, confirm: ConfirmFn,
                on_event: EventFn | None = None,
                provider_text: str | None = None,
                decider_text: str | None = None,
                synthetic: bool = False,
                control: StopControl | None = None) -> Agent:
    """Wire an Agent from settings + probed backends."""
    from .backends import choose_backends, probe_env

    env = probe_env()
    choice = choose_backends(env)
    spec = ProviderSpec.parse(provider_text or settings.provider)
    provider = Provider(spec)
    decider_spec_text = decider_text or settings.decider
    decider_provider = (Provider(ProviderSpec.parse(decider_spec_text))
                        if decider_spec_text else provider)
    decider = Decider(decider_provider)
    control = control or StopControl()
    # Esc-Esc must kill a session CLI subprocess mid-turn, not just
    # stop consuming its output.
    provider.set_stop_check(lambda: control.stopped)
    if decider_provider is not provider:
        decider_provider.set_stop_check(lambda: control.stopped)
    executor = Executor(mode=mode, backend=choice.input,
                        target_app=settings.target_app)
    screen = None
    if not synthetic and choice.capture != "none":
        screen = Screen(choice.capture, exclude_apps=settings.exclude_apps)
    return Agent(settings, provider, decider, executor, screen,
                 control or StopControl(), confirm, on_event,
                 synthetic=synthetic or screen is None)
