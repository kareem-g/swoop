"""The agent loop: observe -> plan (streamed) -> gate -> act -> repeat.

One command per line is dispatched as soon as its line completes, while
the model is still writing the next. Risk assessment overlaps streaming:
each line is assessed the moment it lands. User input pauses Drive and
Dry-run (takeover); Esc-Esc stops and releases held input.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable

from . import atspi
from .config import Settings, runs_dir
from .decider import Decider, done_looks_verified, looks_blocked
from .executor import Executor, pointer_position
from .grammar import GRAMMAR_HELP, Command, LineSplitter, ParseError, parse_line
from .providers import Provider, ProviderError, ProviderSpec, Turn
from .safety import Risk, StopControl, assess
from .screen import Frame, Screen, crop, jpeg_encode, synthetic_frame
from .timing import ActionTiming, RunLog

SYSTEM_PROMPT = """You are Swoop, a careful desktop agent on Linux.
The user talks, you click. Each turn you get a fresh screenshot and the
state of the task. Work in small, verifiable steps. If unsure, inspect
or say so instead of guessing. Never type passwords. Stop and ask
(say ...) before anything irreversible unless the user explicitly asked
for that exact action.

Batch predictable sequences in ONE turn instead of spending a model
turn per step: to visit a website, one turn is open "Browser",
wait 800, press ctrl+l, type the URL with \n, wait 800 -- then verify
on the next screenshot. If the browser is already open in the
screenshot, skip the open. Only split turns when the next step
depends on what the screen shows (dialogs, search results, editors).
To open an app that is not already open, use: open "App Name", then
wait 800, then look at the next screenshot. wait MS means wait UP TO
MS milliseconds: it returns the moment the screen visibly changes
(near-instant when the app responds), so 800 is a cap for app launch
/ page load, not a fixed sleep. After in-app actions (click, press,
type) wait 300 is plenty. To go to a website, press ctrl+l, type
the URL with \n, then wait 800 once -- do not click around the page
or wait repeatedly; if it has not loaded after two waits, act
(ctrl+l and retype) or say what is blocking. Never click a corner or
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
If the screen is blocked on sign-in, identity verification, a
captcha, a password or payment confirmation, reply done "..." once,
explaining exactly what the user must do, and stop: never retry
around an account or verification wall.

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
    blocked: bool = False   # finished because only the user can proceed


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
        # Session queueing/retrying shows in the thinking panel.
        _status = lambda text: self._emit(  # noqa: E731
            "state", state="thinking", summary=text)
        for _p in (provider, getattr(decider, "provider", None)):
            _setter = getattr(_p, "set_status_callback", None)
            if _setter is not None:
                _setter(_status)
        self.synthetic = synthetic
        self.state = AgentState()
        self._inspect_crop: bytes | None = None
        self._last_pointer: tuple | None = None
        self._run_started = 0.0
        self._actions_done = 0
        self._turn_sequences: list[tuple] = []
        self._current_sequence: list[str] = []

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
        # Drive/dry-run planners act on screenshot coordinates; the
        # AT-SPI walk is only needed for Background mode or an
        # explicit target app. Unbounded it cost ~70s on a loaded
        # web page -- most of a 95s run. Even then it is budgeted.
        if self.synthetic:
            return []
        from . import mac
        if mac.is_macos():
            return []  # no AT-SPI on macOS; Drive/dry-run only
        if self.executor.mode != "background" \
                and not self.settings.target_app:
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

    def _budget_exceeded(self) -> str:
        """Plain-words reason when the run budget is spent, else ''."""
        limit_s = float(getattr(self.settings, "max_run_seconds", 180) or 0)
        if limit_s and self._run_started and \
                time.monotonic() - self._run_started > limit_s:
            return (f"stopped: run budget of {limit_s:.0f}s reached "
                    f"after {self._actions_done} actions; "
                    "raise max_run_seconds to allow longer runs")
        limit_a = int(getattr(self.settings, "max_actions", 40) or 0)
        if limit_a and self._actions_done >= limit_a:
            return (f"stopped: action budget of {limit_a} reached; "
                    "raise max_actions to allow longer runs")
        return ""

    # ------------------------------------------------------------------ run
    def run(self, request: str) -> AgentState:
        self.state.request = request
        log = RunLog(runs_dir(), request=request,
                     provider=str(self.provider.spec),
                     mode=self.executor.mode)
        self._emit("state", state="thinking", request=request)
        self._run_started = time.monotonic()
        self._actions_done = 0
        self._turn_sequences = []
        if self.provider.spec.vendor == "muse-agent":
            return self._run_muse_agent(request, log)
        try:
            for turn_no in range(1, self.settings.max_turns + 1):
                if self.control.stopped:
                    self.state.summary = self.control.reason
                    break
                if not self.control.wait_if_paused():
                    self.state.summary = self.control.reason
                    break
                budget = self._budget_exceeded()
                if budget:
                    self.state.summary = budget
                    self._emit("state", state="idle", summary=budget)
                    break
                finished = self._turn(turn_no, log)
                if finished or self.state.done:
                    break
                # Cross-turn repeat guard: the same effective command
                # sequence three turns running means the planner is
                # looping (e.g. re-typing a URL at a sign-in wall).
                seq = tuple(self._current_sequence)
                if seq:
                    self._turn_sequences.append(seq)
                if len(self._turn_sequences) >= 3 and \
                        self._turn_sequences[-1] == \
                        self._turn_sequences[-2] == \
                        self._turn_sequences[-3]:
                    self.state.summary = (
                        "stopped: the same steps repeated for 3 turns "
                        f"({'; '.join(seq)}); the screen is probably "
                        "waiting on you or the approach is not working")
                    self._emit("state", state="idle",
                               summary=self.state.summary)
                    break
            else:
                self.state.summary = (
                    f"stopped after {self.settings.max_turns} turns "
                    "without a done command")
        except ProviderError as exc:
            # Plain hand-over, never a traceback: the run log and the
            # UI both get the reason.
            self.state.summary = f"stopped: {exc}"
            # One plain line only: state+summary. (Also emitting an
            # "error" event made the GUI show the failure twice.)
            self._emit("state", state="error", summary=self.state.summary)
        finally:
            for _p in (self.provider,
                       getattr(self.decider, "provider", None)):
                _close = getattr(_p, "close", None)
                if _close is not None:
                    try:
                        _close()
                    except Exception:
                        pass
            self.executor.release_all()
            log.finish(self.state.summary or "finished")
            self._emit("state", state="done" if self.state.done else "idle",
                       summary=self.state.summary,
                       run_log=str(log.path))
        return self.state

    def _run_muse_agent(self, request: str, log: RunLog) -> AgentState:
        """Whole-task delegation to the Muse agent over MCP.

        No capture, no element walk, no injected input from Swoop:
        the agent controls this machine with its own tools and
        replies with a summary. Dry-run must NOT delegate -- there
        is no way to preview what another agent will do -- so it
        hands over with a plain blocked summary instead."""
        started = time.monotonic()
        try:
            if self.executor.mode == "dry-run":
                self.state.done = True
                self.state.blocked = True
                self.state.summary = (
                    "Blocked — needs you: the Muse (agent) provider "
                    "delegates the whole task to your Muse agent, so "
                    "dry-run cannot preview it and nothing was sent. "
                    "Switch to Background or Drive to delegate, or "
                    "pick a planner provider for dry-run.")
                self._emit("say", text=self.state.summary)
                return self.state
            if self.control.stopped:
                self.state.summary = self.control.reason
                return self.state
            self._emit("state", state="working",
                       summary="delegating to the Muse agent…")
            reply = self.provider.delegate(request,
                                           mode=self.executor.mode)
            summary = " ".join(reply.split())[:1000] or \
                "Muse agent finished without a summary."
            self.state.done = True
            self.state.summary = summary
            self._emit("say", text=f"Muse agent: {summary[:400]}")
            self._emit("command",
                       command=f'done "{summary[:120]}"',
                       mode=self.executor.mode, point=None)
            return self.state
        except ProviderError as exc:
            self.state.summary = f"stopped: {exc}"
            self._emit("state", state="error",
                       summary=self.state.summary)
            return self.state
        finally:
            log.write({"type": "turn", "turn": 1,
                       "observation_ms": 0.0, "elements_ms": 0.0,
                       "elements": 0, "image_kb": 0.0,
                       "stream_ms": round(
                           (time.monotonic() - started) * 1000, 1),
                       "turn_total_ms": round(
                           (time.monotonic() - started) * 1000, 1),
                       **getattr(self.provider, "last_timing", {})})
            self.executor.release_all()
            log.finish(self.state.summary or "finished")
            self._emit("state",
                       state="done" if self.state.done else "idle",
                       summary=self.state.summary,
                       run_log=str(log.path))

    def _turn(self, turn_no: int, log: RunLog) -> bool:
        turn_started = time.monotonic()
        self._current_sequence = []
        frame, observation_ms = self._observe()
        elements_started = time.monotonic()
        elements = self._elements()
        elements_ms = (time.monotonic() - elements_started) * 1000
        self.executor.elements = elements
        image = self._inspect_crop or frame.png
        self._inspect_crop = None
        image_media_type = "image/png"
        sent_w, sent_h = frame.width, frame.height
        if self.provider.spec.vendor == "claude-session":
            # Smaller JPEG: less for the model to ingest every turn.
            # Coordinates stay consistent: executor maps from the
            # SENT image size, and the context line says so.
            image, sent_w, sent_h = jpeg_encode(image, max_width=1280)
            if image[:2] == b"\xff\xd8":
                image_media_type = "image/jpeg"
            self.executor.frame_size = (sent_w, sent_h)

        context_lines = [f"User request: {self.state.request}",
                         f"Mode: {self.executor.mode}",
                         f"Frame: {sent_w}x{sent_h} "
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
            sx = sent_w / dw if dw else 1.0
            sy = sent_h / dh if dh else 1.0
            context_lines.append(
                f"Accessibility elements in {self.settings.target_app or 'focused app'} "
                "(coordinates are screenshot pixels):")
            context_lines.extend(
                "  " + el.label(sx, sy, frame.origin[0], frame.origin[1])
                for el in elements)
        user_text = "\n".join(context_lines)

        turn = Turn(system=SYSTEM_PROMPT, user_text=user_text,
                    image_png=image, image_media_type=image_media_type,
                    history=self.state.history[-8:])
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
            if self._budget_exceeded():
                self.state.summary = self._budget_exceeded()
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
        # Turn-level timing: where the wall time actually went,
        # including gaps no action clock covers (elements walk,
        # provider startup/first chunk, verifier).
        log.write({"type": "turn", "turn": turn_no,
                   "observation_ms": round(observation_ms, 1),
                   "elements_ms": round(elements_ms, 1),
                   "elements": len(elements),
                   "image_kb": round(len(image) / 1024, 1),
                   "stream_ms": round(
                       (time.monotonic() - stream_started) * 1000, 1),
                   "turn_total_ms": round(
                       (time.monotonic() - turn_started) * 1000, 1),
                   **getattr(self.provider, "last_timing", {})})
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
        # Repeat guard sees every command (wait-only turns looping
        # must trip it too); action budget counts real actions only.
        self._current_sequence.append(cmd.raw)
        if cmd.verb not in ("wait", "say", "note", "done", "inspect"):
            self._actions_done += 1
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
            # Short settle, then return the moment the screen moves.
            # wait_changed polls thumbnails only; the old loop did a
            # full capture+encode per poll and compared the frame to
            # itself, so it always burned ~2.7s after every action.
            time.sleep(0.12)
            try:
                self.screen.wait_changed(timeout_s=0.9)
            except Exception:
                pass
        timing.feedback_ms = (time.monotonic() - feedback_started) * 1000
        log.action(timing)

        if cmd.verb == "done":
            if looks_blocked(str(cmd.args[0])):
                # Legitimate hand-over: sign-in / verification /
                # captcha / payment needs the user. Accept at once
                # instead of verifier-rejecting into a retry loop.
                self.state.done = True
                self.state.blocked = True
                self.state.summary = ("Blocked — needs you: "
                                      + str(cmd.args[0]))
                self._emit("state", state="done",
                           summary=self.state.summary)
                return True
            if self.executor.mode != "dry-run" and not self.synthetic \
                    and self.screen is not None \
                    and not done_looks_verified(self.state.request,
                                                str(cmd.args[0])):
                try:
                    fresh = self.screen.capture()
                    verdict = self.decider.ask(
                        "done",
                        f"Request: {self.state.request}\n"
                        f"Claimed summary: {cmd.args[0]}\n"
                        "Look at the screenshot: is the requested result "
                        "actually visible and complete (not typed into a "
                        "wrong app or an existing file)? If the screen "
                        "is blocked on sign-in, identity verification, "
                        "captcha, a password or payment confirmation "
                        "that only the user can complete, answer true: "
                        "the agent is finished and must hand over.",
                        image_png=fresh.png)
                    if not verdict.answer:
                        self.state.notes.append(
                            "done rejected by verifier: the requested "
                            "result is not visible on screen yet; look "
                            "at the screenshot, fix what is missing "
                            "(do not repeat steps that already worked), "
                            "then done. If the screen needs the user "
                            "(sign-in/verification/captcha/payment), "
                            "say so in done and stop.")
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
    from . import mac
    if mode == "background" and mac.is_macos():
        raise ValueError(mac.BACKGROUND_UNAVAILABLE)
    from .backends import choose_backends, probe_env

    env = probe_env()
    choice = choose_backends(env, capture_pref=settings.capture_backend)
    from .provider_catalog import apply_base_urls
    apply_base_urls(settings.provider_base_urls)
    spec = ProviderSpec.parse(provider_text or settings.provider)
    provider = Provider(spec)
    decider_spec_text = decider_text or settings.decider
    if decider_spec_text:
        decider_provider = Provider(
            ProviderSpec.parse(decider_spec_text))
    elif spec.vendor in ("claude-session", "muse-agent"):
        # No extra CLI/agent call per decision check: local
        # heuristics. An explicit decider still wins.
        decider_provider = None
    else:
        decider_provider = provider
    decider = Decider(decider_provider)
    control = control or StopControl()
    # Esc-Esc must kill a session CLI subprocess mid-turn, not just
    # stop consuming its output.
    provider.set_stop_check(lambda: control.stopped)
    if decider_provider is not None and decider_provider is not provider:
        decider_provider.set_stop_check(lambda: control.stopped)
    executor = Executor(mode=mode, backend=choice.input,
                        target_app=settings.target_app)
    screen = None
    if not synthetic and choice.capture != "none":
        screen = Screen(choice.capture, exclude_apps=settings.exclude_apps)
    executor.screen = screen   # smart waits watch for screen change
    return Agent(settings, provider, decider, executor, screen,
                 control or StopControl(), confirm, on_event,
                 synthetic=synthetic or screen is None)
