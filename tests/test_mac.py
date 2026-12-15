"""macOS port tests: command construction/parsing with mocks.

Runs on Linux: platform is patched, subprocess/which/Quartz are
fakes, nothing touches a real display.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SWOOP_RUNS_DIR",
                      tempfile.mkdtemp(prefix="swoop-test-runs-"))

from swoop import backends, mac
from swoop.screen import synthetic_frame


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Recorder:
    """Fake subprocess.run recording argv, replying per handler."""

    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or (lambda argv: FakeProc())

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return self.handler(list(argv))


def png_writer(width=2560, height=1440):
    png = synthetic_frame(width, height).png

    def handler(argv):
        Path(argv[-1]).write_bytes(png)
        return FakeProc()
    return handler


class FakeQuartz:
    """Just enough Quartz surface for MacInput, recording events."""

    kCGMouseButtonLeft = 0
    kCGMouseButtonRight = 1
    kCGMouseButtonCenter = 2
    kCGHIDEventTap = 0
    kCGMouseEventClickState = 1
    kCGScrollEventUnitLine = 1
    kCGEventMouseMoved = 5
    kCGEventLeftMouseDown = 1
    kCGEventLeftMouseUp = 2
    kCGEventRightMouseDown = 3
    kCGEventRightMouseUp = 4
    kCGEventOtherMouseDown = 25
    kCGEventOtherMouseUp = 26
    kCGEventLeftMouseDragged = 6
    kCGEventFlagMaskCommand = 1 << 20
    kCGEventFlagMaskShift = 1 << 17
    kCGEventFlagMaskAlternate = 1 << 19
    kCGEventFlagMaskControl = 1 << 18

    def __init__(self):
        self.posted = []
        self.created = []

    def CGEventCreateMouseEvent(self, _src, kind, point, button):
        event = ("mouse", kind, point, button)
        self.created.append(event)
        return event

    def CGEventCreateScrollWheelEvent(self, _src, unit, count, dy, dx):
        event = ("scroll", unit, count, dy, dx)
        self.created.append(event)
        return event

    def CGEventCreateKeyboardEvent(self, _src, code, down):
        event = ["key", code, down, None, None]
        self.created.append(event)
        return event

    def CGEventKeyboardSetUnicodeString(self, event, length, text):
        event[3] = (length, text)

    def CGEventSetFlags(self, event, flags):
        event[4] = flags

    def CGEventSetIntegerValueField(self, event, field, value):
        self.created.append(("field", event, field, value))

    def CGEventPost(self, tap, event):
        self.posted.append(event)

    def CGEventCreate(self, _src):
        return "event"

    def CGEventGetLocation(self, _event):
        return (123.0, 456.0)


def no_cliclick(name):
    return None


def with_cliclick(name):
    return "/opt/homebrew/bin/cliclick" if name == "cliclick" else None


class PlatformTest(unittest.TestCase):
    def test_is_macos(self):
        self.assertTrue(mac.is_macos("darwin"))
        self.assertFalse(mac.is_macos("linux"))


class CaptureTest(unittest.TestCase):
    def test_screencapture_argv(self):
        self.assertEqual(mac.screencapture_argv("/tmp/f.png"),
                         ["screencapture", "-x", "-t", "png", "/tmp/f.png"])

    def test_capture_png(self):
        runner = Recorder(png_writer(800, 600))
        png = mac.capture_png(runner=runner)
        self.assertEqual(runner.calls[0][:3],
                         ["screencapture", "-x", "-t"])
        from swoop.screen import png_dimensions
        self.assertEqual(png_dimensions(png), (800, 600))

    def test_capture_png_failure_names_permission(self):
        runner = Recorder(lambda argv: FakeProc(1, stderr="nope"))
        with self.assertRaises(mac.MacError) as ctx:
            mac.capture_png(runner=runner)
        self.assertIn("Screen Recording", str(ctx.exception))

    def test_capture_frame_displays_are_points(self):
        mac._LOGICAL_CACHE.clear()
        write_png = png_writer(5120, 2880)

        def handler(argv):
            if argv[0] == "screencapture":
                return write_png(argv)
            return FakeProc()  # system_profiler: no parseable size
        frame = mac.capture_frame(runner=Recorder(handler))
        # No Quartz/system_profiler in the fake runner reply for
        # system_profiler (empty stdout) -> pixels assumed points.
        self.assertEqual(frame.backend, "screencapture")
        self.assertEqual(frame.displays, [(0, 0, 5120, 2880)])
        mac._LOGICAL_CACHE.clear()

    def test_parse_system_profiler(self):
        text = ("Displays:\n  Resolution: 5120 x 2880 Retina\n"
                "  UI Looks like: 2560 x 1440 @ 60.00Hz\n")
        self.assertEqual(mac.parse_system_profiler_displays(text),
                         (2560, 1440))
        self.assertEqual(mac.parse_system_profiler_displays(
            "Resolution: 5120 x 2880 Retina"), (2560, 1440))
        self.assertEqual(mac.parse_system_profiler_displays(
            "Resolution: 1920 x 1080"), (1920, 1080))
        self.assertEqual(mac.parse_system_profiler_displays(""), (0, 0))

    def test_logical_size_via_system_profiler(self):
        mac._LOGICAL_CACHE.clear()
        runner = Recorder(lambda argv: FakeProc(
            stdout="UI Looks like: 2560 x 1440"))
        size = mac.logical_display_size(
            5120, 2880, runner=runner, quartz_loader=lambda: None)
        self.assertEqual(size, (2560, 1440))
        # Cached: second call does not shell out again.
        mac.logical_display_size(5120, 2880, runner=runner,
                                 quartz_loader=lambda: None)
        self.assertEqual(len(runner.calls), 1)
        mac._LOGICAL_CACHE.clear()

    def test_screen_backend_screencapture(self):
        from swoop.screen import Screen
        screen = Screen("screencapture")
        with mock.patch.object(mac, "capture_png",
                               return_value=synthetic_frame(5120, 2880).png), \
                mock.patch.object(mac, "logical_display_size",
                                  return_value=(2560, 1440)):
            frame = screen.capture()
        self.assertEqual(frame.displays, [(0, 0, 2560, 1440)])
        self.assertEqual(frame.backend, "screencapture")


class BackendChoiceTest(unittest.TestCase):
    def _env(self, tools, platform="darwin"):
        return backends.probe_env(
            {}, which=lambda n: f"/usr/bin/{n}" if n in tools else None,
            platform_name=platform)

    def test_darwin_choice(self):
        env = self._env({"screencapture", "osascript", "ffmpeg",
                         "cliclick"})
        self.assertTrue(env.is_macos)
        self.assertEqual(env.session_type, "macos")
        choice = backends.choose_backends(env)
        self.assertEqual((choice.capture, choice.input, choice.audio),
                         ("screencapture", "mac", "avfoundation"))

    def test_darwin_capture_pref(self):
        env = self._env({"screencapture", "osascript"})
        choice = backends.choose_backends(
            env, capture_pref="screencapture")
        self.assertEqual(choice.capture, "screencapture")
        choice = backends.choose_backends(env, capture_pref="portal")
        self.assertEqual(choice.capture, "none")
        self.assertIn("macOS", choice.capture_why)

    def test_linux_screencapture_pref_falls_back(self):
        env = backends.probe_env(
            {"DISPLAY": ":0"},
            which=lambda n: f"/usr/bin/{n}"
            if n in ("xdotool", "scrot") else None,
            platform_name="linux")
        choice = backends.choose_backends(
            env, portal=False, has_mss=False,
            capture_pref="screencapture")
        self.assertEqual(choice.capture, "scrot")
        self.assertIn("screencapture", backends.CAPTURE_BACKENDS)


class InputConstructionTest(unittest.TestCase):
    def test_cliclick_args(self):
        self.assertEqual(mac.cliclick_args("move", 10, 20), ["m:10,20"])
        self.assertEqual(mac.cliclick_args("click", 10, 20), ["c:10,20"])
        self.assertEqual(mac.cliclick_args("click", 10, 20, count=2),
                         ["dc:10,20"])
        self.assertEqual(
            mac.cliclick_args("click", 10, 20, button="right"),
            ["rc:10,20"])
        self.assertEqual(mac.cliclick_args("down", 1, 2), ["dd:1,2"])
        self.assertEqual(mac.cliclick_args("up", 1, 2), ["du:1,2"])
        with self.assertRaises(mac.MacError):
            mac.cliclick_args("click", 1, 2, button="middle")

    def test_cliclick_preferred_for_mouse(self):
        runner = Recorder()
        inp = mac.MacInput(runner=runner, which=with_cliclick,
                           quartz_loader=lambda: FakeQuartz())
        inp.click(100, 200, "left", 2)
        self.assertEqual(runner.calls,
                         [["/opt/homebrew/bin/cliclick", "dc:100,200"]])
        self.assertEqual(inp.mouse_route, "cliclick")

    def test_system_events_fallback_click_and_limits(self):
        runner = Recorder()
        inp = mac.MacInput(runner=runner, which=no_cliclick,
                           quartz_loader=lambda: None)
        inp.click(10, 20)
        self.assertEqual(runner.calls[0][0], "osascript")
        self.assertIn("click at {10, 20}", runner.calls[0][2])
        for action in (lambda: inp.move(1, 2),
                       lambda: inp.click(1, 2, "right"),
                       lambda: inp.scroll(0, 3),
                       lambda: inp.drag(0, 0, 5, 5)):
            with self.assertRaises(mac.MacError) as ctx:
                action()
            self.assertIn("cliclick", str(ctx.exception))

    def test_quartz_click_scroll_type_press(self):
        quartz = FakeQuartz()
        inp = mac.MacInput(runner=Recorder(), which=no_cliclick,
                           quartz_loader=lambda: quartz)
        inp.click(50, 60, "right", 1)
        kinds = [e[1] for e in quartz.posted if e[0] == "mouse"]
        self.assertIn(FakeQuartz.kCGEventRightMouseDown, kinds)
        inp.scroll(2, 3)  # grammar dy>0 = down; Quartz flips sign
        self.assertIn(("scroll", 1, 2, -3, -2), quartz.created)
        inp.type_text("hi")
        self.assertTrue(any(e[0] == "key" and e[3] == (2, "hi")
                            for e in quartz.created))
        inp.press("cmd+l")
        key_events = [e for e in quartz.created if e[0] == "key"]
        self.assertTrue(any(e[1] == mac.mac_keycode("l")
                            and e[4] == FakeQuartz.kCGEventFlagMaskCommand
                            for e in key_events))
        self.assertEqual(inp.pointer_position(), (123, 456))

    def test_osascript_keyboard_scripts(self):
        self.assertIn('keystroke "l" using {command down}',
                      mac.osascript_press_script("cmd+l"))
        self.assertIn("key code 36", mac.osascript_press_script("enter"))
        self.assertIn("key code 123 using {shift down}",
                      mac.osascript_press_script("shift+left"))
        script = mac.osascript_type_script('say "hi"\\bye\nnext')
        self.assertIn('keystroke "say \\"hi\\"\\\\bye"', script)
        self.assertIn("key code 36", script)
        self.assertIn("key down command",
                      mac.osascript_key_event_script("cmd", True))
        with self.assertRaises(mac.MacError):
            mac.osascript_press_script("nosuchkey")
        with self.assertRaises(mac.MacError):
            mac.osascript_key_event_script("a", True)

    def test_keycodes(self):
        self.assertEqual(mac.mac_keycode("enter"), 36)
        self.assertEqual(mac.mac_keycode("esc"), 53)
        self.assertEqual(mac.mac_keycode("a"), 0)
        self.assertIsNone(mac.mac_keycode("nosuchkey"))
        self.assertEqual(mac.split_key_combo("cmd+shift+l"),
                         (["cmd", "shift"], "l"))

    def test_drag_via_cliclick(self):
        runner = Recorder()
        inp = mac.MacInput(runner=runner, which=with_cliclick,
                           quartz_loader=lambda: None)
        inp.drag(0, 0, 100, 50)
        words = [call[1] for call in runner.calls]
        self.assertEqual(words[0], "m:0,0")
        self.assertEqual(words[1], "dd:0,0")
        self.assertEqual(words[-1], "du:100,50")

    def test_launch_app(self):
        runner = Recorder()
        self.assertEqual(mac.launch_app("Notes", runner=runner),
                         "launched Notes")
        self.assertEqual(runner.calls, [["open", "-a", "Notes"]])
        bad = Recorder(lambda argv: FakeProc(1, stderr="no such app"))
        with self.assertRaises(mac.MacError):
            mac.launch_app("Nope", runner=bad)


class ProbeTest(unittest.TestCase):
    def test_screen_recording_probe(self):
        ok, detail = mac.probe_screen_recording(
            runner=Recorder(png_writer(800, 600)))
        self.assertTrue(ok)
        self.assertIn("800x600", detail)
        ok, detail = mac.probe_screen_recording(
            runner=Recorder(lambda argv: FakeProc(1, stderr="denied")))
        self.assertFalse(ok)
        self.assertIn("Screen Recording", detail)

    def test_accessibility_probe(self):
        ok, _ = mac.probe_accessibility(
            runner=Recorder(lambda argv: FakeProc(stdout="1")),
            quartz_loader=lambda: None)
        self.assertTrue(ok)
        ok, detail = mac.probe_accessibility(
            runner=Recorder(lambda argv: FakeProc(
                1, stderr="osascript is not allowed assistive access. "
                          "(-1719)")),
            quartz_loader=lambda: None)
        self.assertFalse(ok)
        self.assertIn("Accessibility", detail)

    def test_doctor_checks_rows(self):
        def handler(argv):
            if argv[0] == "screencapture":
                return png_writer(800, 600)(argv)
            return FakeProc(stdout="1")
        rows = mac.doctor_checks(runner=Recorder(handler),
                                 which=no_cliclick,
                                 quartz_loader=lambda: None)
        names = [r[0] for r in rows]
        self.assertIn("screen recording", names)
        self.assertIn("accessibility", names)
        self.assertIn("background mode", names)


class ExecutorDispatchTest(unittest.TestCase):
    def _executor(self):
        from swoop.executor import Executor
        calls = []

        class FakeMac:
            last_point = None

            def __getattr__(self, name):
                def record(*args, **kwargs):
                    calls.append((name, args, kwargs))
                return record
        fake = FakeMac()
        executor = Executor(mode="drive", backend="mac")
        executor._mac = lambda: fake
        return executor, calls

    def test_drive_verbs_dispatch_to_mac(self):
        from swoop.grammar import parse_line
        executor, calls = self._executor()
        for line in ("move 10 20", "click 10 20 right", "double 5 5",
                     "drag 0 0 9 9", "scroll 10 20 0 3",
                     'type "milk"', "press cmd+l", "hold shift",
                     "release shift"):
            result = executor.execute(parse_line(line))
            self.assertTrue(result.ok, (line, result.detail))
            self.assertTrue(result.injected)
        names = [c[0] for c in calls]
        for expected in ("move", "click", "drag", "scroll",
                         "type_text", "press", "key_event"):
            self.assertIn(expected, names)

    def test_background_refused_on_mac(self):
        from swoop.executor import Executor
        from swoop.grammar import parse_line
        executor = Executor(mode="background", backend="mac")
        with mock.patch.object(mac, "is_macos", return_value=True):
            result = executor.execute(parse_line("click 10 10"))
        self.assertFalse(result.ok)
        self.assertIn("unavailable on macOS", result.detail)

    def test_open_uses_open_a_on_mac(self):
        from swoop.executor import Executor
        from swoop.grammar import parse_line
        executor = Executor(mode="drive", backend="mac")
        with mock.patch.object(mac, "is_macos", return_value=True), \
                mock.patch.object(mac, "launch_app",
                                  return_value="launched Notes") as launch:
            result = executor.execute(parse_line('open "Notes"'))
        self.assertTrue(result.ok)
        launch.assert_called_once_with("Notes")


class IntegrationTest(unittest.TestCase):
    def test_cli_gui_dispatches_to_gui_mac(self):
        from swoop import cli, gui_mac
        with mock.patch.object(mac, "is_macos", return_value=True), \
                mock.patch.object(gui_mac, "main",
                                  return_value=7) as gui_main:
            self.assertEqual(cli.cmd_gui(None), 7)
            gui_main.assert_called_once_with()

    def test_cli_background_refused_on_mac(self):
        from swoop import cli
        args = cli.build_parser().parse_args(
            ["run", "--background", "--text", "hi"])
        with mock.patch.object(mac, "is_macos", return_value=True):
            self.assertEqual(cli.cmd_run(args), 2)

    def test_gui_mac_helpers(self):
        from swoop import gui_mac
        self.assertEqual(gui_mac.MODES, ("dry-run", "drive"))
        self.assertEqual(
            gui_mac.format_event("command", {"command": "click 1 2"}),
            "  -> click 1 2")
        self.assertEqual(gui_mac.format_event("nope", {}), "")

    def test_doctor_mac_branch(self):
        from swoop import doctor
        rows = [("input", True, "backend: mac", ""),
                ("screen recording", True, "ok", ""),
                ("accessibility", False, "no", mac.ACCESSIBILITY_FIX),
                ("background mode", True, "unavailable", "")]
        env = backends.probe_env(
            {}, which=lambda n: f"/usr/bin/{n}"
            if n in ("screencapture", "osascript") else None,
            platform_name="darwin")
        with mock.patch.object(mac, "is_macos", return_value=True), \
                mock.patch.object(mac, "doctor_checks",
                                  return_value=rows), \
                mock.patch.object(doctor, "probe_env",
                                  return_value=env):
            checks, info = doctor.run_checks()
        names = [c.name for c in checks]
        self.assertIn("screen recording", names)
        self.assertIn("accessibility", names)
        self.assertNotIn("accessibility (AT-SPI)", names)
        self.assertEqual(info["choice"].capture, "screencapture")
        self.assertEqual(info["choice"].input, "mac")

    def test_voice_avfoundation_command(self):
        from swoop.voice import capture_command
        cmd = capture_command("avfoundation", "/tmp/x.wav", 6)
        self.assertEqual(cmd[:5],
                         ["ffmpeg", "-y", "-f", "avfoundation", "-i"])
        self.assertIn("-t", cmd)
        self.assertEqual(cmd[-1], "/tmp/x.wav")

    def test_config_dirs_on_mac(self):
        from swoop import config
        with mock.patch.object(config.sys, "platform", "darwin"), \
                mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                config.config_dir(),
                Path.home() / "Library" / "Application Support"
                / "Swoop")
            self.assertEqual(config.state_dir(),
                             config.config_dir() / "state")

    def test_install_mac_script(self):
        script = (Path(__file__).resolve().parent.parent
                  / "packaging" / "install-mac.sh")
        self.assertTrue(os.access(script, os.X_OK))
        subprocess.run(["sh", "-n", str(script)], check=True)
        text = script.read_text()
        for needle in ("Swoop.app", "Info.plist", "iconutil", "sips",
                       ".local/bin", "venv", "app.swoop.Swoop"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
