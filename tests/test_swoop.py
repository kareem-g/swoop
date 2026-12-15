"""Offline unit tests: no key, no network, no display needed."""
import json
import os
import sys
import tempfile
import pathlib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["SWOOP_RUNS_DIR"] = tempfile.mkdtemp(prefix="swoop-test-runs-")

from swoop import backends, brain, decider, distro, grammar, mcp, providers
from swoop import safety, timing
from swoop.executor import Executor, evdev_code, xdotool_key
from swoop.screen import png_dimensions, synthetic_frame


class GrammarTest(unittest.TestCase):
    def test_pointer_verbs(self):
        self.assertEqual(grammar.parse_line("move 10 20").args, [10, 20])
        cmd = grammar.parse_line("click 5 6 right x2")
        self.assertEqual(cmd.args, [5, 6, "right", 2])
        self.assertEqual(grammar.parse_line("double 1 2").verb, "double")
        self.assertEqual(grammar.parse_line("drag 1 2 3 4").point, (3, 4))
        self.assertEqual(grammar.parse_line("scroll 9 9 0 -3").args,
                         [9, 9, 0, -3])
        self.assertEqual(grammar.parse_line("inspect 0 0 100 50").verb,
                         "inspect")

    def test_text_and_keys(self):
        self.assertEqual(grammar.parse_line('type "hello world"').args,
                         ["hello world"])
        self.assertEqual(grammar.parse_line("press ctrl+l").args, ["ctrl+l"])
        self.assertEqual(grammar.parse_line("hold shift").verb, "hold")
        self.assertEqual(grammar.parse_line("release mouse").args, ["mouse"])
        self.assertEqual(grammar.parse_line("wait 250").args, [250])
        self.assertEqual(grammar.parse_line('say "hi there"').args,
                         ["hi there"])
        self.assertEqual(grammar.parse_line('done "all set"').verb, "done")

    def test_elements_and_tasks(self):
        self.assertEqual(grammar.parse_line("press #3").args, [3])
        cmd = grammar.parse_line('type #2 "oat milk"')
        self.assertEqual((cmd.verb, cmd.args), ("type_elem", [2, "oat milk"]))
        self.assertEqual(grammar.parse_line("focus #1").verb, "focus_elem")
        self.assertEqual(grammar.parse_line('task add "open notes"').verb,
                         "task_add")
        self.assertEqual(grammar.parse_line("task activate 2").args, [2])
        self.assertEqual(grammar.parse_line("task done").args, [0])
        self.assertEqual(grammar.parse_line('note "remember this"').verb,
                         "note")

    def test_ignored_and_bad_lines(self):
        self.assertIsNone(grammar.parse_line(""))
        self.assertIsNone(grammar.parse_line("# a comment"))
        with self.assertRaises(grammar.ParseError):
            grammar.parse_line("frobnicate 1 2")
        with self.assertRaises(grammar.ParseError):
            grammar.parse_line("click x y")
        with self.assertRaises(grammar.ParseError):
            grammar.parse_line('type "unbalanced')

    def test_line_splitter_streams(self):
        splitter = grammar.LineSplitter()
        self.assertEqual(splitter.feed("move 1"), [])
        self.assertEqual(splitter.feed(" 2\nclick 3 4\nsay \"h"),
                         ["move 1 2", "click 3 4"])
        self.assertEqual(splitter.flush(), ['say "h'])


class SafetyTest(unittest.TestCase):
    def test_out_of_frame_blocked(self):
        cmd = grammar.parse_line("click 5000 10")
        risk = safety.assess(cmd, frame_size=(1280, 720))
        self.assertEqual(risk.level, "block")

    def test_risky_element_confirms(self):
        cmd = grammar.parse_line("press #1")
        risk = safety.assess(cmd, element_label="Send message")
        self.assertEqual(risk.level, "confirm")
        risk = safety.assess(cmd, element_label="Delete draft")
        self.assertEqual(risk.level, "confirm")

    def test_enter_in_message_context_confirms(self):
        cmd = grammar.parse_line("press enter")
        self.assertEqual(
            safety.assess(cmd, context_text="reply to the message").level,
            "confirm")
        self.assertEqual(
            safety.assess(cmd, context_text="open the file").level, "ok")

    def test_plain_click_ok(self):
        cmd = grammar.parse_line("click 100 100")
        self.assertEqual(
            safety.assess(cmd, frame_size=(1280, 720)).level, "ok")

    def test_esc_esc(self):
        control = safety.StopControl()
        self.assertFalse(control.note_escape(now=100.0))
        self.assertTrue(control.note_escape(now=100.5))
        self.assertTrue(control.stopped)
        slow = safety.StopControl()
        slow.note_escape(now=100.0)
        self.assertFalse(slow.note_escape(now=102.0))
        self.assertFalse(slow.stopped)

    def test_scrub(self):
        text = "failed with sk-abcdefgh12345678 and Bearer xyz"
        cleaned = safety.scrub(text, ["xyz"])
        self.assertNotIn("sk-abcdefgh", cleaned)
        self.assertNotIn("xyz", cleaned)


class DeciderTest(unittest.TestCase):
    def test_heuristics(self):
        d = decider.Decider(None)
        self.assertTrue(d.ask("for_me", "open the notes app").answer)
        self.assertFalse(d.ask("for_me", "the weather is nice").answer)
        self.assertTrue(d.ask("complete", "open the notes app").answer)
        self.assertFalse(d.ask("complete", "open the").answer)
        self.assertTrue(d.ask("risky", "delete the draft").answer)
        self.assertFalse(d.ask("risky", "open the draft").answer)
        self.assertTrue(d.ask("done", "file saved successfully").answer)
        self.assertEqual(
            d.ask("pick", "choose the second one",
                  options=["first", "second"]).answer, "second")

    def test_provider_structured(self):
        class FakeProvider:
            class spec:
                vendor = "openai"

            def complete(self, system, user):
                return '{"answer": true}'

        d = decider.Decider(FakeProvider())
        decision = d.ask("done", "anything")
        self.assertTrue(decision.answer)
        self.assertEqual(decision.source, "provider")

    def test_provider_failure_falls_back(self):
        class BrokenProvider:
            class spec:
                vendor = "openai"

            def complete(self, system, user):
                raise RuntimeError("down")

        d = decider.Decider(BrokenProvider())
        decision = d.ask("risky", "pay the invoice")
        self.assertTrue(decision.answer)
        self.assertEqual(decision.source, "heuristic")


class ProviderTest(unittest.TestCase):
    def test_spec_parse(self):
        spec = providers.ProviderSpec.parse("openrouter:openai/gpt-5-mini")
        self.assertEqual((spec.vendor, spec.model),
                         ("openrouter", "openai/gpt-5-mini"))
        with self.assertRaises(ValueError):
            providers.ProviderSpec.parse("nope:model")
        with self.assertRaises(ValueError):
            providers.ProviderSpec.parse("justtext")

    def test_request_shaping(self):
        turn = providers.Turn(system="sys", user_text="hi",
                              image_png=b"\x89PNG fake")
        for vendor in ("openai", "anthropic", "gemini", "ollama",
                       "lmstudio", "vllm", "openai-compatible",
                       "openrouter"):
            spec = providers.ProviderSpec(vendor, "m")
            url, headers, body = providers.build_request(spec, turn, "k")
            self.assertTrue(url.startswith("http"), vendor)
            self.assertIn("m", json.dumps(body))
            # The key travels in headers, never in the body.
            self.assertNotIn('"k"', json.dumps(body))

    def test_delta_parsing(self):
        self.assertEqual(providers.delta_text(
            "openai", {"choices": [{"delta": {"content": "hi"}}]}), "hi")
        self.assertEqual(providers.delta_text(
            "anthropic", {"type": "content_block_delta",
                          "delta": {"text": "yo"}}), "yo")
        self.assertEqual(providers.delta_text(
            "gemini", {"candidates": [{"content": {
                "parts": [{"text": "a"}, {"text": "b"}]}}]}), "ab")
        self.assertEqual(providers.delta_text(
            "ollama", {"message": {"content": "ok"}}), "ok")
        self.assertEqual(providers.delta_text("openai", {"junk": 1}), "")

    def test_demo_provider_offline(self):
        provider = providers.Provider(
            providers.ProviderSpec.parse("demo:scripted"))
        text = "".join(provider.stream(
            providers.Turn(system="s", user_text="u")))
        self.assertIn("click 640 360", text)


class DistroTest(unittest.TestCase):
    def _detect(self, text):
        return distro.detect_distro(text, which=lambda name: None)

    def test_families(self):
        cases = [
            ('ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04"', "debian", "apt"),
            ('ID=debian', "debian", "apt"),
            ('ID=fedora', "fedora", "dnf"),
            ('ID=rhel\nID_LIKE="fedora"', "fedora", "dnf"),
            ('ID=arch', "arch", "pacman"),
            ('ID=manjaro\nID_LIKE=arch', "arch", "pacman"),
            ('ID=opensuse-tumbleweed', "suse", "zypper"),
            ('ID=alpine', "alpine", "apk"),
            ('ID=void', "unknown", ""),
        ]
        for text, family, manager in cases:
            found = self._detect(text)
            self.assertEqual((found.family, found.manager),
                             (family, manager), text)

    def test_install_hints(self):
        hints = {
            "debian": "sudo apt install -y xdotool",
            "fedora": "sudo dnf install -y xdotool",
            "arch": "sudo pacman -S --needed xdotool",
            "suse": "sudo zypper install -y xdotool",
            "alpine": "sudo apk add xdotool",
        }
        for family, expected in hints.items():
            d = distro.Distro(family=family)
            self.assertEqual(d.install_hint("xdotool"), expected)


class BackendSelectionTest(unittest.TestCase):
    def _env(self, environ, tools):
        return backends.probe_env(
            environ, which=lambda name: f"/usr/bin/{name}"
            if name in tools else None)

    def test_gnome_wayland_portal(self):
        env = self._env(
            {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "GNOME",
             "WAYLAND_DISPLAY": "wayland-0"},
            {"pw-record", "gdbus", "gnome-screenshot"})
        self.assertEqual(env.compositor, "gnome")
        choice = backends.choose_backends(env, portal=True, mutter=False)
        self.assertEqual((choice.capture, choice.input, choice.audio,
                          choice.shortcut),
                         ("portal", "portal", "pipewire", "portal"))
        choice = backends.choose_backends(env, portal=True, mutter=True)
        self.assertEqual(choice.input, "mutter")

    def test_kde_wayland_portal(self):
        env = self._env(
            {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE",
             "WAYLAND_DISPLAY": "wayland-0"},
            {"parecord", "gdbus"})
        self.assertEqual(env.compositor, "kde")
        choice = backends.choose_backends(env, portal=True,
                                          has_appindicator=True)
        self.assertEqual(choice.capture, "portal")
        self.assertEqual(choice.audio, "pulse")
        self.assertEqual(choice.tray, "appindicator")

    def test_sway_wlroots_grim_ydotool(self):
        env = self._env(
            {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "sway",
             "WAYLAND_DISPLAY": "wayland-1"},
            {"grim", "ydotool", "arecord"})
        self.assertEqual(env.compositor, "wlroots")
        choice = backends.choose_backends(env, portal=False,
                                          has_layer_shell=True)
        self.assertEqual((choice.capture, choice.input, choice.audio,
                          choice.overlay, choice.shortcut),
                         ("grim", "ydotool", "alsa", "layer-shell",
                          "in-app"))

    def test_x11_xdotool(self):
        env = self._env(
            {"XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "XFCE",
             "DISPLAY": ":0"},
            {"xdotool", "scrot", "arecord"})
        choice = backends.choose_backends(env, portal=False, has_mss=False)
        self.assertEqual((choice.capture, choice.input, choice.shortcut),
                         ("scrot", "xdotool", "x11-grab"))

    def test_headless(self):
        env = self._env({}, set())
        choice = backends.choose_backends(env, portal=False, has_mss=False)
        self.assertEqual((choice.capture, choice.input), ("none", "none"))
        self.assertFalse(env.has_display)


class ExecutorTest(unittest.TestCase):
    def test_dry_run_injects_nothing(self):
        executor = Executor(mode="dry-run", backend="none")
        result = executor.execute(grammar.parse_line("click 10 10"))
        self.assertTrue(result.ok)
        self.assertFalse(result.injected)

    def test_background_refuses_pointer(self):
        executor = Executor(mode="background", backend="none")
        result = executor.execute(grammar.parse_line("click 10 10"))
        self.assertFalse(result.ok)
        self.assertIn("never moves the pointer", result.detail)

    def test_coordinate_mapping(self):
        executor = Executor(frame_size=(1280, 720),
                            display_size=(2560, 1440))
        self.assertEqual(executor.map_point(640, 360), (1280, 720))

    def test_key_maps(self):
        self.assertEqual(xdotool_key("ctrl+l"), "ctrl+l")
        self.assertEqual(xdotool_key("enter"), "Return")
        self.assertEqual(evdev_code("enter"), 28)
        self.assertEqual(evdev_code("a"), 30)
        self.assertIsNone(evdev_code("nosuchkey"))


class TimingTest(unittest.TestCase):
    def test_run_log_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = timing.RunLog(Path(tmp), request="test",
                                provider="demo:scripted", mode="dry-run")
            log.action(timing.ActionTiming(
                command="click 1 2", turn=1, observation_ms=10,
                transport_ms=20, inference_ms=30, dispatch_ms=1,
                app_response_ms=5, feedback_ms=7, outcome="dry-run"))
            log.finish("done")
            records = timing.load_run(log.path)
            table = timing.replay_table(records)
            self.assertIn("click 1 2", table)
            self.assertIn("73", table)  # total ms


class BrainFramingTest(unittest.TestCase):
    def test_encode_decode_roundtrip(self):
        payload = json.dumps({"type": "ping"}).encode()
        frame = brain.encode_frame(payload)
        opcode, decoded, used = brain.decode_frame(frame)
        self.assertEqual((opcode, decoded), (1, payload))
        self.assertEqual(used, len(frame))

    def test_masked_client_frame(self):
        payload = b"hello"
        mask = b"\x01\x02\x03\x04"
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        frame = bytes([0x81, 0x80 | len(payload)]) + mask + masked
        opcode, decoded, _used = brain.decode_frame(frame)
        self.assertEqual(decoded, payload)

    def test_accept_key_known_vector(self):
        # RFC 6455 example.
        self.assertEqual(
            brain.ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")


class McpTest(unittest.TestCase):
    def test_tools_list_and_decide(self):
        server = mcp.SwoopMCP()
        reply = server.handle_rpc({"jsonrpc": "2.0", "id": 1,
                                   "method": "tools/list"})
        names = [t["name"] for t in reply["result"]["tools"]]
        for expected in ("swoop_observe", "swoop_run_task",
                         "swoop_task_status", "swoop_tasks", "swoop_act",
                         "swoop_decide", "swoop_point", "swoop_stop",
                         "swoop_set_mode"):
            self.assertIn(expected, names)
        out = server.call_tool("swoop_decide",
                               {"kind": "risky", "text": "delete it"})
        self.assertTrue(out["answer"])

    def test_act_dry_run_and_pointer_gate(self):
        server = mcp.SwoopMCP()
        out = server.call_tool("swoop_act", {"command": "click 10 10"})
        self.assertTrue(out["ok"])
        self.assertFalse(out["injected"])
        out = server.call_tool("swoop_point", {"x": 1, "y": 2})
        self.assertFalse(out["ok"])  # pointer lane off by default


class ScreenTest(unittest.TestCase):
    def test_synthetic_frame(self):
        frame = synthetic_frame()
        self.assertEqual((frame.width, frame.height), (1280, 720))
        self.assertEqual(png_dimensions(frame.png), (1280, 720))
        self.assertGreater(len(frame.png), 100)

    def test_capture_crop_origin_and_mapping(self):
        from swoop.executor import Executor
        from swoop.grammar import parse_line
        from swoop.screen import Screen
        screen = Screen("portal", crop_rect=(1920, 0, 2560, 1440))
        screen._grab = lambda: synthetic_frame(4480, 1440).png
        frame = screen.capture()
        self.assertEqual(frame.origin, (1920, 0))
        self.assertEqual(frame.displays, [(0, 0, 2560, 1440)])
        executor = Executor(mode="drive", backend="mutter")
        executor.frame_size = (frame.width, frame.height)
        executor.display_size = (2560, 1440)
        executor.frame_origin = frame.origin
        self.assertEqual(executor.map_point(frame.width // 2,
                                            frame.height // 2),
                         (3200, 720))
        self.assertEqual(parse_line('type "milk\\neggs"').args,
                         ["milk\neggs"])

    def test_displays_carry_real_desktop_size(self):
        # Downscaled frame, but displays must report the original
        # desktop size so screenshot pixels map to screen points.
        from swoop.screen import Screen
        screen = Screen("portal", max_width=800)
        screen._grab = lambda: synthetic_frame(1600, 900).png
        frame = screen.capture()
        self.assertEqual(frame.width, 800)
        self.assertEqual(frame.displays, [(0, 0, 1600, 900)])


class OpenVerbTest(unittest.TestCase):
    def test_open_grammar_and_dry_run(self):
        from swoop.executor import Executor
        from swoop.grammar import parse_line
        cmd = parse_line('open "Text Editor"')
        self.assertEqual((cmd.verb, cmd.args), ("open", ["Text Editor"]))
        result = Executor(mode="dry-run").execute(cmd)
        self.assertTrue(result.ok)
        self.assertFalse(result.injected)


class PortalStreamTest(unittest.TestCase):
    def test_pick_stream_dual_monitor(self):
        from swoop.executor import keysym_for, pick_stream
        streams = [(1, 0, 0, 1920, 1080), (2, 1920, 0, 2560, 1440)]
        self.assertEqual(pick_stream(streams, 3000, 700), (2, 1080, 700))
        self.assertEqual(pick_stream(streams, 100, 100), (1, 100, 100))
        self.assertIsNone(pick_stream([], 0, 0))
        self.assertEqual(keysym_for("\n"), 0xFF0D)
        self.assertEqual(keysym_for("a"), ord("a"))


class DemoAgentTest(unittest.TestCase):
    def test_demo_run_completes(self):
        from swoop.agent import build_agent
        from swoop.config import Settings
        events = []
        agent = build_agent(
            Settings(), "dry-run", lambda cmd, risk: False,
            on_event=lambda kind, payload: events.append(kind),
            provider_text="demo:scripted", synthetic=True)
        state = agent.run("type my list")
        self.assertTrue(state.done)
        self.assertIn("command", events)


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
mode = os.environ.get("FAKE_CLAUDE_MODE", "ready")
log = os.environ.get("FAKE_CLAUDE_LOG", "")
def note(**kw):
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps(kw) + "\n")
if args == ["--version"]:
    print("9.9.9 (Claude Code)"); raise SystemExit(0)
if args == ["auth", "status"]:
    if mode == "old":
        print("error: unknown command 'auth'", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"loggedIn": mode == "ready",
                      "subscriptionType": "pro",
                      "email": "should-not-surface@example.com"}))
    raise SystemExit(0)
# planner call: warm stream-json loop (one reply per input line),
# or one-shot when stdin is a plain prompt.
def respond(prompt):
    note(argv=args, prompt_has_frame=("frame.png" in prompt
                                     or '"type": "image"' in prompt
                                     or '"type":"image"' in prompt),
         inline_image='"image"' in prompt,
         frame_exists=os.path.exists("frame.png"),
         cwd=os.getcwd(),
         api_key_in_env="ANTHROPIC_API_KEY" in os.environ)
    if mode == "logged-out":
        print(json.dumps({"type": "result", "is_error": True,
                          "result": "Not logged in. Please run /login"}),
              flush=True)
        return 1
    if mode == "limit":
        print(json.dumps({"type": "result", "is_error": True,
                          "result": "Usage limit reached"}), flush=True)
        return 1
    for chunk in ['say "on it"\ncli', 'ck 10 20\n', 'done "finished"\n']:
        print(json.dumps({"type": "stream_event", "event": {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": chunk}}}),
            flush=True)
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text",
         "text": 'say "on it"\nclick 10 20\ndone "finished"\n'}]}}),
        flush=True)
    print(json.dumps({"type": "result", "is_error": False,
                      "result": 'say "on it"\nclick 10 20\ndone "finished"'}),
          flush=True)
    return 0

if mode == "crash-first":
    prior = 0
    if log and os.path.exists(log):
        prior = len(open(log).read().splitlines())
    note(argv=args, crash=True)
    if prior == 0:
        raise SystemExit(1)
if "--input-format" in args:
    for line in sys.stdin:
        if line.strip():
            rc = respond(line)
            if rc:
                raise SystemExit(rc)
else:
    raise SystemExit(respond(sys.stdin.read()))
'''


class ClaudeSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="swoop-fake-claude-")
        self.cli = os.path.join(self.tmp, "claude")
        Path(self.cli).write_text(FAKE_CLAUDE)
        os.chmod(self.cli, 0o755)
        self.log = os.path.join(self.tmp, "log.jsonl")
        self._env = {k: os.environ.get(k) for k in
                     ("SWOOP_CLAUDE_CLI", "FAKE_CLAUDE_MODE",
                      "FAKE_CLAUDE_LOG", "ANTHROPIC_API_KEY")}
        os.environ["SWOOP_CLAUDE_CLI"] = self.cli
        os.environ["FAKE_CLAUDE_LOG"] = self.log
        os.environ["FAKE_CLAUDE_MODE"] = "ready"
        os.environ["ANTHROPIC_API_KEY"] = "test-key-must-not-pass"

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _log_entries(self):
        return [json.loads(line)
                for line in Path(self.log).read_text().splitlines()]

    def test_alias_mapping(self):
        self.assertEqual(providers.session_model("sonnet"), "sonnet")
        self.assertEqual(providers.session_model("HAIKU"), "haiku")
        self.assertEqual(providers.session_model("opus"), "opus")
        self.assertEqual(providers.session_model(""), "sonnet")
        self.assertEqual(providers.session_model("claude-sonnet-5-5"),
                         "claude-sonnet-5-5")
        spec = providers.ProviderSpec.parse("claude-session:haiku")
        self.assertEqual(spec.vendor, "claude-session")

    def test_stream_dispatch_and_frame_cleanup(self):
        provider = providers.Provider(
            providers.ProviderSpec.parse("claude-session:haiku"))
        self.assertEqual(provider.key, "")   # no key lookup for session
        text = "".join(provider.stream(providers.Turn(
            system="sys", user_text="User request: click it",
            image_png=b"\x89PNG fake frame")))
        # Partials dispatched once; full assistant/result not duplicated.
        self.assertEqual(text.count("click 10 20"), 1)
        self.assertIn('done "finished"', text)
        entry = self._log_entries()[-1]
        self.assertIn("--model", entry["argv"])
        self.assertEqual(entry["argv"][entry["argv"].index("--model") + 1],
                         "haiku")
        self.assertIn("stream-json", entry["argv"])
        self.assertTrue(entry["prompt_has_frame"])
        self.assertTrue(entry["inline_image"])  # no Read round-trip
        self.assertFalse(entry["frame_exists"])
        self.assertFalse(entry["api_key_in_env"])  # session, not key
        self.assertIn("--input-format", entry["argv"])
        self.assertIn("--safe-mode", entry["argv"])
        # Warm process: second turn reuses it (one spawn, two replies).
        text2 = "".join(provider.stream(providers.Turn(
            system="sys", user_text="again", image_png=b"\x89PNG x")))
        self.assertIn('done "finished"', text2)
        provider.close()
        self.assertFalse(os.path.exists(entry["cwd"]))

    def test_status_states(self):
        ready = providers.claude_session_status()
        self.assertEqual(ready.state, "ready")
        self.assertEqual(ready.plan, "pro")
        self.assertNotIn("example.com", ready.detail)
        os.environ["FAKE_CLAUDE_MODE"] = "logged-out"
        self.assertEqual(providers.claude_session_status().state,
                         "logged-out")
        os.environ["FAKE_CLAUDE_MODE"] = "old"
        self.assertEqual(providers.claude_session_status().state,
                         "unknown")
        missing = providers.claude_session_status(cli="")
        self.assertEqual(missing.state, "missing")
        self.assertIn("claude-session:sonnet", missing.detail)

    def test_plain_errors(self):
        for mode, needle in (("logged-out", "not logged in"),
                             ("limit", "plan limit")):
            os.environ["FAKE_CLAUDE_MODE"] = mode
            provider = providers.Provider(
                providers.ProviderSpec.parse("claude-session:sonnet"))
            with self.assertRaises(providers.ProviderError) as ctx:
                "".join(provider.stream(providers.Turn(
                    system="s", user_text="u")))
            self.assertIn(needle, str(ctx.exception))

    def test_decider_via_session(self):
        # complete() path (decider) goes through the same CLI stream.
        provider = providers.Provider(
            providers.ProviderSpec.parse("claude-session:haiku"))
        raw = provider.complete("sys", "question?")
        self.assertIn("click 10 20", raw)


if __name__ == "__main__":
    unittest.main()


class LiveTestFixesTest(unittest.TestCase):
    """Regressions from the 2026-12-15 youtube.com live run."""

    def test_open_fuzzy_matching(self):
        from swoop.executor import (DesktopEntry, app_match_score,
                                    find_desktop_app, parse_desktop_file)
        # "Chromium" must match "Chromium Web Browser" (snap entry).
        self.assertGreater(app_match_score(
            "Chromium", "Chromium Web Browser",
            "chromium_chromium.desktop", "", "/snap/bin/chromium %U"), 0)
        self.assertEqual(app_match_score(
            "Text Editor", "Text Editor", "org.gnome.TextEditor.desktop"),
            100)
        self.assertEqual(app_match_score(
            "Chromium", "Firefox", "firefox.desktop"), 0)
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp)
            (apps / "chromium_chromium.desktop").write_text(
                "[Desktop Entry]\nType=Application\n"
                "Name=Chromium Web Browser\nExec=/snap/bin/chromium %U\n"
                "Keywords=web;browser;\n")
            (apps / "chromium_daemon.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Chromium Daemon\n"
                "Exec=/snap/bin/chromium --daemon\nNoDisplay=true\n")
            (apps / "org.gnome.TextEditor.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Text Editor\n"
                "Exec=gnome-text-editor %U\n")
            entry = find_desktop_app("Chromium", dirs=[apps])
            self.assertEqual(entry.name, "Chromium Web Browser")
            self.assertEqual(find_desktop_app("text editor",
                                              dirs=[apps]).name,
                             "Text Editor")
            self.assertIsNone(find_desktop_app("Nonexistent App",
                                               dirs=[apps]))
            parsed = parse_desktop_file(apps / "chromium_daemon.desktop")
            self.assertTrue(parsed.no_display)

    def test_backend_gnome_detection_without_desktop_env(self):
        from swoop.backends import choose_backends, probe_env
        # SSH-style env: no XDG_CURRENT_DESKTOP, session desktop only.
        env = probe_env({"WAYLAND_DISPLAY": "wayland-0",
                         "XDG_SESSION_DESKTOP": "ubuntu"},
                        which=lambda name: "/usr/bin/" + name)
        choice = choose_backends(env, portal=True, mutter=True)
        self.assertEqual(choice.input, "mutter")
        # Even with no desktop hints at all, a reachable Mutter wins
        # over the portal (stream-less portal sessions reject motion).
        env2 = probe_env({"WAYLAND_DISPLAY": "wayland-0"},
                         which=lambda name: "" if name == "grim"
                         else "/usr/bin/" + name)
        self.assertEqual(env2.compositor, "unknown")
        choice2 = choose_backends(env2, portal=True, mutter=True)
        self.assertEqual(choice2.input, "mutter")

    def test_portal_move_without_streams_errors_clearly(self):
        from swoop.executor import PortalInput, clamp_to_stream
        portal = PortalInput()
        portal._session = "/session"      # pretend session exists
        portal._streams = []
        with self.assertRaises(RuntimeError) as ctx:
            portal.move(100, 100)
        self.assertIn("no screen streams", str(ctx.exception))
        streams = [("/s1", 0, 0, 1920, 1080),
                   ("/s2", 1920, 0, 2560, 1440)]
        self.assertEqual(clamp_to_stream(streams, "/s2", 9999, -5),
                         (2559, 0))

    def _agent_with_script(self, turns, **settings_kw):
        from swoop.agent import Agent
        from swoop.config import Settings
        from swoop.decider import Decider
        from swoop.executor import Executor
        from swoop.providers import ProviderSpec
        from swoop.safety import StopControl

        class StubProvider:
            spec = ProviderSpec.parse("demo:scripted")
            last_transport_ms = 0.0

            def __init__(self):
                self.turns = list(turns)

            def stream(self, turn):
                lines = self.turns.pop(0) if self.turns else []
                for line in lines:
                    yield line + "\n"

        settings = Settings(**settings_kw)
        return Agent(settings, StubProvider(), Decider(None),
                     Executor(mode="dry-run"), None, StopControl(),
                     lambda cmd, risk: False, synthetic=True)

    def test_blocked_done_accepted(self):
        agent = self._agent_with_script([[
            'done "It redirected to a Google sign-in page; verify '
            'your identity with a phone prompt or SMS code. '
            'This needs you."']])
        state = agent.run("open youtube")
        self.assertTrue(state.done)
        self.assertTrue(state.blocked)
        self.assertIn("Blocked — needs you", state.summary)

    def test_cross_turn_repeat_guard(self):
        turn = ["press ctrl+l", 'type "youtube.com\\n"']
        agent = self._agent_with_script([turn] * 10, max_turns=10)
        state = agent.run("open youtube")
        self.assertFalse(state.done)
        self.assertIn("same steps repeated for 3 turns", state.summary)

    def test_action_budget_stops_run(self):
        agent = self._agent_with_script(
            [["click 10 10", "click 20 20", "click 30 30",
              "click 40 40"]], max_actions=2, max_run_seconds=600)
        state = agent.run("click things")
        self.assertIn("action budget of 2", state.summary)

    def test_cli_events_flush(self):
        import io
        from swoop import cli

        class FlushRecorder(io.StringIO):
            flushes = 0

            def flush(self):
                self.flushes += 1
                super().flush()

        recorder = FlushRecorder()
        old = cli.sys.stdout
        cli.sys.stdout = recorder
        try:
            cli._print_event("command", {"command": "click 1 2"})
        finally:
            cli.sys.stdout = old
        self.assertIn("click 1 2", recorder.getvalue())
        self.assertGreaterEqual(recorder.flushes, 1)

    def test_capture_if_changed_and_wait_changed(self):
        from swoop.screen import Screen, synthetic_frame
        frames = [synthetic_frame(1280, 720).png,
                  synthetic_frame(1280, 720).png]
        # Second frame differs: blank vs synthetic drawing.
        from swoop.screen import _blank_png
        frames[1] = _blank_png(1280, 720)
        screen = Screen("portal")
        grabs = iter(frames + frames[1:])
        screen._grab = lambda: next(grabs)
        first = screen.capture()
        self.assertIsNotNone(first)
        changed = screen.capture_if_changed()
        self.assertIsNotNone(changed)   # was always None (self-diff)
        screen2 = Screen("portal")
        seq = iter([frames[0], frames[0], frames[1]])
        screen2._grab = lambda: next(seq)
        screen2.capture()
        self.assertTrue(screen2.wait_changed(timeout_s=2.0))


class SmartWaitTest(unittest.TestCase):
    """wait MS is a cap: return early when the screen changes."""

    def _executor(self, mode="drive", change_after=0.1):
        import time as _time
        from swoop.executor import Executor

        class FakeScreen:
            def wait_changed(self, timeout_s=0.9, patient=False):
                if change_after is None or change_after > timeout_s:
                    _time.sleep(timeout_s)
                    return False
                _time.sleep(change_after)
                return True

        ex = Executor(mode=mode, backend="mutter")
        ex.screen = FakeScreen()
        return ex

    def _timed_wait(self, ex, ms):
        import time as _time
        from swoop import grammar
        started = _time.monotonic()
        result = ex.execute(grammar.parse_line(f"wait {ms}"))
        return result, _time.monotonic() - started

    def test_wait_returns_early_on_change(self):
        result, elapsed = self._timed_wait(
            self._executor(change_after=0.1), 1500)
        self.assertTrue(result.ok)
        self.assertLess(elapsed, 0.9)          # not the full 1500ms
        self.assertIn("screen changed", result.detail)
        self.assertIn("cap 1500ms", result.detail)

    def test_wait_full_cap_when_no_change(self):
        result, elapsed = self._timed_wait(
            self._executor(change_after=None), 600)
        self.assertGreaterEqual(elapsed, 0.55)
        self.assertLess(elapsed, 1.2)
        self.assertIn("timeout", result.detail)

    def test_wait_floor_and_settle_respected(self):
        # Instant change: ~50ms floor + ~50ms settle, near-instant.
        _result, elapsed = self._timed_wait(
            self._executor(change_after=0), 1500)
        self.assertGreaterEqual(elapsed, 0.08)
        self.assertLess(elapsed, 0.5)

    def test_wait_dry_run_does_not_sleep(self):
        result, elapsed = self._timed_wait(
            self._executor(mode="dry-run", change_after=None), 1500)
        self.assertLess(elapsed, 0.1)
        self.assertIn("dry-run", result.detail)

    def test_wait_background_also_smart(self):
        result, elapsed = self._timed_wait(
            self._executor(mode="background", change_after=0.1), 1500)
        self.assertLess(elapsed, 0.9)
        self.assertIn("screen changed", result.detail)

    def test_wait_without_capture_falls_back_to_sleep(self):
        from swoop.executor import Executor
        ex = Executor(mode="drive", backend="mutter")
        result, elapsed = self._timed_wait(ex, 300)
        self.assertGreaterEqual(elapsed, 0.28)
        self.assertIn("no capture", result.detail)

    def test_wait_changed_patient_polls_past_early_verdict(self):
        import time as _time
        from swoop.screen import Screen, synthetic_frame, _blank_png
        frames = [synthetic_frame(1280, 720).png,
                  _blank_png(1280, 720)]
        screen = Screen("portal")
        seq = iter([frames[0], frames[0], frames[0], frames[1]])

        def slow_grab():
            _time.sleep(0.3)
            return next(seq)

        screen._grab = slow_grab
        screen.capture()               # baseline (slow grab 1)
        # Grabs 2-3 unchanged (~0.6s: past the 0.5s early verdict),
        # grab 4 changed. Non-patient would give up; patient must not.
        self.assertTrue(screen.wait_changed(timeout_s=2.0,
                                            patient=True))


class SessionRetryLockTest(unittest.TestCase):
    """Transient code-1/no-message: one retry; calls serialize."""

    def _fake_cli(self, tmp, fail_first=True):
        import os, stat
        script = pathlib.Path(tmp) / "claude"
        counter = pathlib.Path(tmp) / "count"
        script.write_text(
            "#!/bin/sh\n"
            "read line\n"
            f"n=$(cat {counter} 2>/dev/null || echo 0)\n"
            f"n=$((n+1)); echo $n > {counter}\n"
            + ("if [ $n -eq 1 ]; then exit 1; fi\n" if fail_first
               else "echo '{\"type\":\"system\",\"subtype\":\"init\"}'\n"
                    "exit 1\n")
            + "echo '{\"type\":\"stream_event\",\"event\":{\"type\":"
              "\"content_block_delta\",\"delta\":{\"type\":"
              "\"text_delta\",\"text\":\"say \\\"hi\\\"\\n\"}}}'\n"
            "echo '{\"type\":\"result\",\"is_error\":false,"
            "\"result\":\"say \\\"hi\\\"\"}'\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return str(script), counter

    def _provider(self, tmp, cli):
        import os
        os.environ["SWOOP_CLAUDE_CLI"] = cli
        os.environ["XDG_STATE_HOME"] = tmp
        from swoop.providers import Provider, ProviderSpec
        return Provider(ProviderSpec.parse("claude-session:haiku"))

    def test_transient_failure_retries_once_and_succeeds(self):
        import os, tempfile
        from swoop.providers import Turn
        with tempfile.TemporaryDirectory() as tmp:
            cli, counter = self._fake_cli(tmp, fail_first=True)
            provider = self._provider(tmp, cli)
            statuses = []
            provider.set_status_callback(statuses.append)
            try:
                text = "".join(provider.stream(
                    Turn(system="s", user_text="hi")))
            finally:
                os.environ.pop("SWOOP_CLAUDE_CLI", None)
                os.environ.pop("XDG_STATE_HOME", None)
            self.assertIn("hi", text)
            self.assertEqual(counter.read_text().strip(), "2")
            self.assertTrue(any("retrying" in t for t in statuses))

    def test_failure_detail_keeps_last_events(self):
        import os, tempfile
        from swoop.providers import Turn, ProviderError
        with tempfile.TemporaryDirectory() as tmp:
            cli, counter = self._fake_cli(tmp, fail_first=False)
            provider = self._provider(tmp, cli)
            try:
                with self.assertRaises(ProviderError) as ctx:
                    "".join(provider.stream(
                        Turn(system="s", user_text="hi")))
            finally:
                os.environ.pop("SWOOP_CLAUDE_CLI", None)
                os.environ.pop("XDG_STATE_HOME", None)
            self.assertIn("last events: system:init", str(ctx.exception))
            self.assertEqual(counter.read_text().strip(), "2")  # retried

    def test_session_lock_serializes(self):
        import os, tempfile, threading, time
        from swoop.providers import _acquire_session_lock
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_STATE_HOME"] = tmp
            try:
                first = _acquire_session_lock()
                self.assertIsNotNone(first)
                got = []
                statuses = []
                thread = threading.Thread(
                    target=lambda: got.append(
                        _acquire_session_lock(status=statuses.append)))
                thread.start()
                time.sleep(0.4)
                self.assertEqual(got, [])          # still queued
                first.close()
                thread.join(timeout=5)
                self.assertEqual(len(got), 1)      # then it proceeds
                self.assertTrue(any("waiting" in t for t in statuses))
                got[0].close()
            finally:
                os.environ.pop("XDG_STATE_HOME", None)


class BlockedWordsTest(unittest.TestCase):
    def test_signin_buttons_are_not_blocked(self):
        from swoop.decider import looks_blocked
        self.assertFalse(looks_blocked(
            "github.com is loading. The GitHub header and the "
            "Sign in / Sign up buttons are showing."))
        self.assertTrue(looks_blocked(
            "redirected to a Google sign-in page; verify your "
            "identity to continue"))
        self.assertTrue(looks_blocked("captcha needs you"))


class ProviderCatalogTest(unittest.TestCase):
    def test_catalog_and_config_strings(self):
        from swoop.provider_catalog import (CATALOG, info_for,
                                           provider_config_string,
                                           split_config_string)
        vendors = [i.vendor for i in CATALOG]
        self.assertEqual(vendors, ["claude-session", "anthropic",
                                   "openai", "gemini", "openrouter",
                                   "ollama", "lmstudio", "vllm",
                                   "openai-compatible", "muse-agent",
                                   "demo"])
        self.assertEqual(provider_config_string("claude-session", ""),
                         "claude-session:sonnet")
        self.assertEqual(provider_config_string("anthropic", "x"),
                         "anthropic:x")
        self.assertEqual(split_config_string("ollama:qwen2.5vl"),
                         ("ollama", "qwen2.5vl"))
        self.assertEqual(split_config_string("bogus:thing"),
                         ("demo", "scripted"))
        # Key field visibility rules.
        self.assertFalse(info_for("claude-session").key_field_visible)
        self.assertFalse(info_for("demo").key_field_visible)
        self.assertTrue(info_for("anthropic").key_field_visible)
        self.assertTrue(info_for("ollama").key_field_visible)
        self.assertTrue(info_for("openai-compatible").base_url_field)
        self.assertFalse(info_for("openai").base_url_field)

    def test_link_check_mapping_with_mocks(self):
        import urllib.error
        from swoop.provider_catalog import check_provider
        from swoop.providers import SessionStatus

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        ok = check_provider("openai", key="k",
                            opener=lambda req: Resp())
        self.assertTrue(ok.ok)
        self.assertIn("linked", ok.text)
        self.assertNotIn("k", ok.text.split("linked")[0][-2:])

        def denied(req):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)

        bad = check_provider("anthropic", key="secret-value",
                             opener=denied)
        self.assertFalse(bad.ok)
        self.assertIn("key rejected", bad.text)
        self.assertNotIn("secret-value", bad.text)

        def down(req):
            raise urllib.error.URLError("refused")

        unreach = check_provider("ollama", opener=down)
        self.assertFalse(unreach.ok)
        self.assertIn("unreachable", unreach.text)

        no_key = check_provider("openai", key="",
                                opener=lambda req: Resp())
        # env may provide a key in some environments; only assert the
        # no-key wording when it actually took that path.
        if not no_key.ok:
            self.assertIn("no API key", no_key.text)

        ready = check_provider(
            "claude-session",
            session_status=lambda: SessionStatus(
                "ready", "logged in via Claude Code (pro plan)"))
        self.assertTrue(ready.ok)
        logged_out = check_provider(
            "claude-session",
            session_status=lambda: SessionStatus("logged-out", "x"))
        self.assertFalse(logged_out.ok)
        self.assertIn("not logged in", logged_out.text)
        self.assertTrue(check_provider("demo").ok)

    def test_thinking_panel_state(self):
        from swoop.gui import ThinkingPanel
        panel = ThinkingPanel()
        panel.set_state("thinking")
        panel.add_command("click 10 20", point=[100, 200])
        self.assertEqual(panel.state, "working")
        self.assertIn("-> click 10 20", panel.body_text)
        self.assertEqual(panel.target, "target 100,200")
        panel.set_confirm("press enter", "sends")
        self.assertIn("Risky action", panel.confirm_text)
        panel.clear_confirm()
        self.assertEqual(panel.confirm_text, "")
        panel.set_state("bogus")
        self.assertEqual(panel.state, "idle")

    def test_provider_error_plain_not_traceback(self):
        from swoop import cli
        from swoop.providers import ProviderError

        def boom(_args):
            raise ProviderError("Claude session call failed. detail")

        old = cli.cmd_demo
        cli.cmd_demo = boom
        try:
            code = cli.main(["demo"])
        finally:
            cli.cmd_demo = old
        self.assertEqual(code, 1)


class BrainClientTimeoutTest(unittest.TestCase):
    def test_reader_socket_has_no_idle_timeout(self):
        # Regression: connect timeout stayed on the socket, reader
        # died after 3s idle, GUI thinking panel never updated.
        import swoop.gui as gui

        class FakeSock:
            timeout = "unset"

            def sendall(self, data):
                pass

            def recv(self, n):
                return b"HTTP/1.1 101 Switching Protocols\r\n\r\n"

            def settimeout(self, value):
                self.timeout = value

        fake = FakeSock()
        old = gui.socket.create_connection
        gui.socket.create_connection = lambda addr, timeout=3: fake
        try:
            client = gui.BrainClient(lambda msg: None)
            # Reader thread will block on recv returning handshake
            # bytes; make recv raise after connect instead.
            fake.recv = lambda n: (_ for _ in ()).throw(OSError("x")) \
                if fake.timeout is None else \
                b"HTTP/1.1 101 Switching Protocols\r\n\r\n"
            self.assertTrue(client.connect())
            self.assertIsNone(fake.timeout)
        finally:
            gui.socket.create_connection = old


class PermanentCaptureTest(unittest.TestCase):
    """Capture permission must be permanent, not per-capture."""

    def _gnome_env(self):
        return backends.probe_env(
            {"XDG_SESSION_TYPE": "wayland",
             "XDG_CURRENT_DESKTOP": "GNOME",
             "WAYLAND_DISPLAY": "wayland-0"},
            which=lambda name: f"/usr/bin/{name}")

    def test_gnome_prefers_mutter_capture_no_prompt(self):
        choice = backends.choose_backends(
            self._gnome_env(), portal=True, mutter=True,
            mutter_capture=True)
        self.assertEqual(choice.capture, "mutter")
        self.assertIn("no consent prompt", choice.capture_why)

    def test_capture_pref_override_and_fallback(self):
        env = self._gnome_env()
        choice = backends.choose_backends(
            env, portal=True, mutter=True, mutter_capture=True,
            capture_pref="portal")
        self.assertEqual(choice.capture, "portal")
        # Unavailable preference falls back to auto, never to none.
        choice = backends.choose_backends(
            env, portal=True, mutter=True, mutter_capture=True,
            capture_pref="grim")
        # grim tool present in this env, so the pref is honoured;
        # with grim absent it must fall back to mutter.
        env2 = backends.probe_env(
            {"XDG_SESSION_TYPE": "wayland",
             "XDG_CURRENT_DESKTOP": "GNOME",
             "WAYLAND_DISPLAY": "wayland-0"},
            which=lambda name: None)
        choice2 = backends.choose_backends(
            env2, portal=True, mutter=True, mutter_capture=True,
            capture_pref="grim")
        self.assertEqual(choice2.capture, "mutter")

    def test_token_persistence_rotation_and_settings_save(self):
        from swoop import screen
        from swoop.config import Settings
        with tempfile.TemporaryDirectory() as tmp:
            old = {k: os.environ.get(k) for k in
                   ("XDG_STATE_HOME", "XDG_DATA_HOME",
                    "XDG_CONFIG_HOME")}
            os.environ["XDG_STATE_HOME"] = tmp + "/state"
            os.environ["XDG_DATA_HOME"] = tmp + "/data"
            os.environ["XDG_CONFIG_HOME"] = tmp + "/config"
            try:
                self.assertEqual(screen.load_portal_token(), "")
                ok, text = screen.capture_permission_status("portal")
                self.assertFalse(ok)
                self.assertIn("prompt once", text)
                screen.save_portal_token("token-one")
                self.assertEqual(screen.load_portal_token(),
                                 "token-one")
                mode = oct(screen.portal_token_path().stat().st_mode)
                self.assertTrue(mode.endswith("600"), mode)
                # Rotation: portal hands back a fresh token.
                screen.save_portal_token("token-two")
                self.assertEqual(screen.load_portal_token(),
                                 "token-two")
                ok, text = screen.capture_permission_status("portal")
                self.assertTrue(ok)
                self.assertIn("persistent", text)
                # Saving settings must never wipe the grant.
                Settings(capture_backend="portal").save()
                self.assertEqual(screen.load_portal_token(),
                                 "token-two")
                self.assertEqual(Settings.load().capture_backend,
                                 "portal")
                # Legacy data-dir token migrates to the state dir.
                screen.clear_portal_token()
                legacy = screen._legacy_token_path()
                legacy.parent.mkdir(parents=True, exist_ok=True)
                legacy.write_text("legacy-token")
                self.assertEqual(screen.load_portal_token(),
                                 "legacy-token")
                self.assertTrue(
                    screen.portal_token_path().exists())
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_mutter_permission_status_permanent(self):
        from swoop import screen
        ok, text = screen.capture_permission_status("mutter")
        self.assertTrue(ok)
        self.assertIn("permanent", text)

    def test_portal_error_mapping_and_retry(self):
        from swoop import screen
        # Timeout first, success on the automatic retry.
        cap = screen._PortalCapture()
        calls = []

        def flaky_ensure():
            calls.append(1)
            if len(calls) == 1:
                raise screen.PortalCaptureError("timed out",
                                                code=None)
            cap._streams = [(1, 0, 0, 10, 10)]

        cap._ensure = flaky_ensure
        old_grab = screen._gst_grab_node
        screen._gst_grab_node = lambda node: synthetic_frame(
            10, 10).png
        try:
            self.assertTrue(cap.grab())
            self.assertEqual(len(calls), 2)
            # Declined with no saved token: approve-once message.
            cap2 = screen._PortalCapture()
            cap2._ensure = lambda: (_ for _ in ()).throw(
                screen.PortalCaptureError("declined", code=1))
            with self.assertRaises(screen.CaptureError) as ctx:
                cap2.grab()
            self.assertIn("never asks again", str(ctx.exception))
            # Timeout twice: timeout message, not declined.
            cap3 = screen._PortalCapture()
            cap3._ensure = lambda: (_ for _ in ()).throw(
                screen.PortalCaptureError("timed out", code=None))
            with self.assertRaises(screen.CaptureError) as ctx:
                cap3.grab()
            self.assertIn("timed out", str(ctx.exception))
        finally:
            screen._gst_grab_node = old_grab

    def test_composite_multi_monitor(self):
        from swoop import screen
        left = synthetic_frame(100, 50).png
        right = synthetic_frame(80, 60).png
        png = screen._composite([(0, 0, 100, 50, left),
                                 (100, 0, 80, 60, right)])
        self.assertEqual(png_dimensions(png), (180, 60))


class SpeedPassTest(unittest.TestCase):
    """0.2.4: warm session, verifier skip, smaller frames, budgets."""

    def test_done_looks_verified(self):
        from swoop.decider import done_looks_verified, looks_blocked
        self.assertTrue(done_looks_verified(
            "Open Chromium and go to github.com",
            "github.com is loading, GitHub header showing"))
        self.assertFalse(done_looks_verified(
            "Open Chromium and go to github.com", "something happened"))
        self.assertFalse(looks_blocked(
            "github.com is loading. The GitHub header and the "
            "Sign in / Sign up buttons are showing, but the rest of "
            "the page was still blank when I looked."))

    def test_jpeg_frame_smaller(self):
        from swoop.screen import jpeg_encode, synthetic_frame
        frame = synthetic_frame(1600, 900)
        data, w, h = jpeg_encode(frame.png, max_width=1280)
        if data[:2] == b"\xff\xd8":      # Pillow present
            self.assertEqual((w, h), (1280, 720))

    def test_atspi_budget_constants(self):
        from swoop import atspi
        self.assertLessEqual(atspi.TIME_BUDGET_S, 1.0)
        self.assertLessEqual(atspi.MAX_NODES, 2000)

    def test_warm_crash_respawn_retry(self):
        # First warm process dies instantly; provider respawns once.
        tmp = tempfile.mkdtemp(prefix="swoop-fake-claude-")
        cli = os.path.join(tmp, "claude")
        Path(cli).write_text(FAKE_CLAUDE)
        os.chmod(cli, 0o755)
        log = os.path.join(tmp, "log.jsonl")
        old = {k: os.environ.get(k) for k in
               ("SWOOP_CLAUDE_CLI", "FAKE_CLAUDE_MODE", "FAKE_CLAUDE_LOG",
                "XDG_STATE_HOME")}
        os.environ.update(SWOOP_CLAUDE_CLI=cli,
                          FAKE_CLAUDE_MODE="crash-first",
                          FAKE_CLAUDE_LOG=log, XDG_STATE_HOME=tmp)
        try:
            provider = providers.Provider(
                providers.ProviderSpec.parse("claude-session:haiku"))
            text = "".join(provider.stream(providers.Turn(
                system="sys", user_text="hi", image_png=b"\x89PNG x")))
            provider.close()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertIn('done "finished"', text)


class SessionDeciderDefaultTest(unittest.TestCase):
    def test_build_agent_session_decider_is_heuristic(self):
        from swoop.agent import build_agent
        from swoop.config import Settings
        agent = build_agent(Settings(), "dry-run",
                            confirm=lambda c, r: True,
                            provider_text="claude-session:sonnet",
                            synthetic=True)
        self.assertIsNone(agent.decider.provider)
        agent.provider.close()


class MuseAgentTest(unittest.TestCase):
    """Mock streamable-HTTP MCP server: initialize/call/SSE/errors."""

    def _serve(self, sse=False, fail_tool=False, gateway_fail_first=False):
        import http.server
        import threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                seen.append({
                    "method": payload.get("method"),
                    "params": payload.get("params") or {},
                    "auth": self.headers.get("Authorization"),
                    "session": self.headers.get("Mcp-Session-Id"),
                })
                if self.headers.get("Authorization") != "Bearer tok-123":
                    body = b'{"error":"unauthorized"}'
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                method = payload.get("method")
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    result = {"protocolVersion": "2025-03-26",
                              "capabilities": {},
                              "serverInfo": {"name": "mock"}}
                elif payload["params"].get("name") == "muse_status":
                    result = {"content": [{"type": "text", "text":
                                json.dumps({"identity": "Dune",
                                            "sessions": [1, 2]})}]}
                elif gateway_fail_first and not getattr(
                        Handler, "_failed_once", False):
                    Handler._failed_once = True
                    result = {"content": [{"type": "text", "text":
                                json.dumps({"ok": False, "error": {
                                    "code": "GATEWAY_ERROR",
                                    "message": "Muse gateway "
                                               "connection failed."}})}]}
                elif fail_tool:
                    result = {"isError": True, "content": [
                        {"type": "text", "text": "boom tok-123"}]}
                else:
                    result = {"content": [{"type": "text", "text":
                                json.dumps({
                                    "ok": True, "sent": True,
                                    "reply": {"text": "task done, "
                                              "list is open"}})}]}
                message = {"jsonrpc": "2.0", "id": payload.get("id"),
                           "result": result}
                if sse:
                    body = ("event: message\ndata: "
                            + json.dumps(message) + "\n\n").encode()
                    ctype = "text/event-stream"
                else:
                    body = json.dumps(message).encode()
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Mcp-Session-Id", "sess-1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                 Handler)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(),
                                 server.server_close()))
        url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
        return url, seen

    def _env(self, url):
        old = {k: os.environ.get(k) for k in
               ("SWOOP_MUSE_AGENT_BASE_URL", "SWOOP_MUSE_AGENT_TOKEN",
                "SWOOP_MUSE_AGENT_WAIT")}
        os.environ.update(SWOOP_MUSE_AGENT_BASE_URL=url,
                          SWOOP_MUSE_AGENT_TOKEN="tok-123",
                          SWOOP_MUSE_AGENT_WAIT="5")

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)

    def test_mcp_client_json_and_session(self):
        url, seen = self._serve()
        client = providers.MuseAgentClient(url, "tok-123")
        value = client.call_tool("muse_status")
        self.assertEqual(value["identity"], "Dune")
        self.assertEqual([s["method"] for s in seen],
                         ["initialize", "notifications/initialized",
                          "tools/call"])
        # Session id issued at initialize is carried afterwards.
        self.assertEqual(seen[2]["session"], "sess-1")
        self.assertTrue(all(s["auth"] == "Bearer tok-123"
                            for s in seen))

    def test_mcp_client_sse_and_status_summary(self):
        url, _seen = self._serve(sse=True)
        summary = providers.muse_agent_status(url, "tok-123")
        self.assertIn("reachable", summary)
        self.assertIn("Dune", summary)
        self.assertNotIn("tok-123", summary)

    def test_mcp_client_auth_and_tool_errors_plain(self):
        url, _seen = self._serve(fail_tool=True)
        with self.assertRaises(providers.ProviderError) as ctx:
            providers.MuseAgentClient(url, "wrong").call_tool(
                "muse_status")
        self.assertIn("rejected the bearer token", str(ctx.exception))
        with self.assertRaises(providers.ProviderError) as ctx:
            providers.MuseAgentClient(url, "tok-123").call_tool(
                "muse_send", {"message": "x"})
        self.assertIn("boom", str(ctx.exception))
        self.assertNotIn("tok-123", str(ctx.exception))

    def test_parse_and_reply_shapes(self):
        sse = ('data: {"jsonrpc":"2.0","method":"ping"}\n'
               'data: {"jsonrpc":"2.0","id":2,"result":{"a":1}}\n')
        self.assertEqual(
            providers.parse_mcp_response(sse, "text/event-stream")
            ["result"], {"a": 1})
        self.assertEqual(providers.muse_reply_text(
            {"ok": True, "reply": {"text": " hi "}}), ("hi", ""))
        _reply, error = providers.muse_reply_text(
            {"ok": False, "sent": True,
             "error": {"code": "TIMEOUT", "message": "no reply"}})
        self.assertEqual(error, "no reply")

    def test_delegate_sends_whole_task_with_thread(self):
        url, seen = self._serve()
        self._env(url)
        provider = providers.Provider(
            providers.ProviderSpec.parse("muse-agent:swoop-thread"))
        reply = provider.delegate("open notes", mode="background")
        self.assertIn("task done", reply)
        call = [s for s in seen if s["method"] == "tools/call"][0]
        args = call["params"]["arguments"]
        self.assertEqual(call["params"]["name"], "muse_send")
        self.assertEqual(args["thread"], "swoop-thread")
        self.assertIn("open notes", args["message"])
        self.assertIn("background", args["message"])
        self.assertEqual(args["wait_seconds"], 5.0)

    def test_delegate_retries_once_on_gateway_failure(self):
        url, seen = self._serve(gateway_fail_first=True)
        self._env(url)
        provider = providers.Provider(
            providers.ProviderSpec.parse("muse-agent:default"))
        reply = provider.delegate("open notes", mode="drive")
        self.assertIn("task done", reply)
        calls = [x for x in seen if x["method"] == "tools/call"]
        self.assertEqual(len(calls), 2)

    def test_agent_dry_run_refuses_and_drive_delegates(self):
        from swoop.agent import build_agent
        from swoop.config import Settings
        url, seen = self._serve()
        self._env(url)
        dry = build_agent(Settings(), "dry-run",
                          confirm=lambda c, r: True,
                          provider_text="muse-agent:default",
                          synthetic=True)
        state = dry.run("open notes")
        self.assertTrue(state.done)
        self.assertTrue(state.blocked)
        self.assertIn("dry-run cannot preview", state.summary)
        self.assertEqual(seen, [])   # nothing was sent
        self.assertIsNone(dry.decider.provider)

        live = build_agent(Settings(), "background",
                           confirm=lambda c, r: True,
                           provider_text="muse-agent:default",
                           synthetic=True)
        state = live.run("open notes")
        self.assertTrue(state.done)
        self.assertIn("task done", state.summary)
        calls = [s for s in seen if s["method"] == "tools/call"]
        self.assertEqual(len(calls), 1)
        # default thread: no thread argument (main chat)
        self.assertNotIn("thread",
                         calls[0]["params"]["arguments"])

    def test_catalog_and_link_check(self):
        from swoop.provider_catalog import (check_provider, info_for,
                                           provider_config_string)
        info = info_for("muse-agent")
        self.assertEqual(info.label, "Muse (agent)")
        self.assertTrue(info.key_field_visible)
        self.assertTrue(info.base_url_field)
        self.assertEqual(provider_config_string("muse-agent", ""),
                         "muse-agent:default")
        no_token = check_provider("muse-agent", key="",
                                  agent_status=lambda b, k: "x")
        # env may hold a token in some environments
        if not no_token.ok:
            self.assertIn("bearer token", no_token.text)
        ok = check_provider(
            "muse-agent", key="tok-123",
            base_url="https://example.invalid/mcp",
            agent_status=lambda b, k: "Muse agent reachable")
        self.assertTrue(ok.ok)
        self.assertNotIn("tok-123", ok.text)


class ThreadDisplayTests(unittest.TestCase):
    THREAD = "057db5ab-e043-4a64-87eb-466040968acd"

    def test_custom_thread_in_preset_options(self):
        from swoop.provider_catalog import preset_options
        options = preset_options("muse-agent", self.THREAD)
        self.assertIn(self.THREAD, options)
        self.assertIn("default", options)

    def test_remembered_model_never_resets_configured_thread(self):
        from swoop.provider_catalog import remembered_model
        configured = f"muse-agent:{self.THREAD}"
        self.assertEqual(
            remembered_model("muse-agent", {}, configured),
            self.THREAD)
        self.assertEqual(
            remembered_model("ollama", {}, configured),
            "qwen2.5vl")
        self.assertEqual(
            remembered_model("muse-agent",
                             {"muse-agent": "other"}, configured),
            "other")

    def test_adopt_external_provider(self):
        from swoop.config import Settings
        gui = Settings(provider="muse-agent:default")
        fresh = Settings(
            provider=f"muse-agent:{self.THREAD}",
            provider_base_urls={"muse-agent": "https://x/mcp"})
        self.assertTrue(gui.adopt_external(
            fresh, "muse-agent:default"))
        self.assertEqual(gui.provider,
                         f"muse-agent:{self.THREAD}")
        # GUI-side edit wins over disk when user changed the field.
        gui2 = Settings(provider="muse-agent:default")
        self.assertFalse(gui2.adopt_external(
            Settings(provider=f"muse-agent:{self.THREAD}"),
            "claude-session:sonnet")
            and gui2.provider != "muse-agent:default")


FAKE_MUSE_MCP = '''#!/usr/bin/env python3
import json, sys, time
log_path, mode = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "ok")
if mode == "exit":
    print("auth failed cookie=hatch_sess=SECRETVALUE", file=sys.stderr)
    sys.exit(3)
if mode == "sleep":
    time.sleep(30)
log = open(log_path, "a", encoding="utf-8")
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    log.write(json.dumps(msg) + "\\n"); log.flush()
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "serverInfo": {"name": "fake-muse-mcp"}}})
    elif method == "tools/call":
        # Notification + server ping before the real answer: the
        # client must skip one and reply to the other.
        send({"jsonrpc": "2.0", "method": "notifications/progress",
              "params": {}})
        send({"jsonrpc": "2.0", "id": 99, "method": "ping"})
        reply = sys.stdin.readline()
        log.write(reply); log.flush()
        name = msg["params"]["name"]
        if name == "muse_status":
            value = {"identity": "Fake", "sessions": [1]}
        else:
            value = {"ok": True, "sent": True,
                     "reply": {"text": "delegated ok"}}
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "content": [{"type": "text", "text": json.dumps(value)}]}})
'''


class MuseStdioTest(unittest.TestCase):
    """Local stdio transport against a fake muse-mcp subprocess."""

    def _fake(self, mode="ok"):
        tmp = tempfile.mkdtemp(prefix="swoop-fake-muse-")
        script = Path(tmp) / "muse-mcp"
        script.write_text(FAKE_MUSE_MCP, encoding="utf-8")
        script.chmod(0o755)
        log = Path(tmp) / "log.jsonl"
        return f"stdio:{script} {log} {mode}", log

    def test_stdio_command_parsing(self):
        self.assertEqual(providers.stdio_command("stdio"),
                         ["muse-mcp"])
        self.assertEqual(providers.stdio_command("stdio:"),
                         ["muse-mcp"])
        self.assertEqual(
            providers.stdio_command("stdio:/opt/venv/bin/muse-mcp"),
            ["/opt/venv/bin/muse-mcp"])
        self.assertEqual(
            providers.stdio_command('stdio:"/path with space/m" --x'),
            ["/path with space/m", "--x"])
        self.assertTrue(providers.is_stdio_endpoint("stdio"))
        self.assertTrue(providers.is_stdio_endpoint("stdio:/x"))
        self.assertFalse(providers.is_stdio_endpoint(
            "https://example.invalid/mcp"))
        with self.assertRaises(providers.ProviderError):
            providers.stdio_command('stdio:"unclosed')

    def test_stdio_roundtrip_no_token(self):
        endpoint, log = self._fake()
        client = providers.MuseAgentClient(endpoint, "tok-secret")
        self.assertEqual(client.token, "")   # never passed locally
        try:
            value = client.call_tool("muse_status")
            self.assertEqual(value["identity"], "Fake")
            value = client.call_tool(
                "muse_send", {"message": "hi", "thread": "t1"})
            self.assertEqual(value["reply"]["text"], "delegated ok")
        finally:
            client.close()
        seen = [json.loads(line) for line in
                log.read_text(encoding="utf-8").splitlines() if line]
        methods = [m.get("method") for m in seen]
        self.assertEqual(methods[:2],
                         ["initialize", "notifications/initialized"])
        self.assertEqual(methods.count("tools/call"), 2)
        # Client answered both server pings.
        ping_replies = [m for m in seen if m.get("id") == 99]
        self.assertEqual(len(ping_replies), 2)
        self.assertNotIn("tok-secret", log.read_text(encoding="utf-8"))

    def test_stdio_status_and_delegate(self):
        endpoint, log = self._fake()
        summary = providers.muse_agent_status(endpoint, "tok-secret")
        self.assertIn("reachable", summary)
        self.assertIn("Fake", summary)
        old = {k: os.environ.get(k) for k in
               ("SWOOP_MUSE_AGENT_BASE_URL", "SWOOP_MUSE_AGENT_WAIT")}
        os.environ["SWOOP_MUSE_AGENT_BASE_URL"] = endpoint
        os.environ["SWOOP_MUSE_AGENT_WAIT"] = "5"
        try:
            provider = providers.Provider(
                providers.ProviderSpec.parse("muse-agent:my-thread"))
            self.assertEqual(provider.key, "")  # no token lookup
            reply = provider.delegate("open notes", mode="background")
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertIn("delegated ok", reply)
        calls = [json.loads(line) for line in
                 log.read_text(encoding="utf-8").splitlines()
                 if '"tools/call"' in line]
        send_args = calls[-1]["params"]["arguments"]
        self.assertEqual(send_args["thread"], "my-thread")
        self.assertIn("open notes", send_args["message"])

    def test_stdio_missing_command_plain(self):
        client = providers.MuseAgentClient(
            "stdio:/nonexistent-dir/muse-mcp")
        with self.assertRaises(providers.ProviderError) as ctx:
            client.call_tool("muse_status")
        self.assertIn("setup-muse", str(ctx.exception))

    def test_stdio_server_exit_scrubbed(self):
        endpoint, _log = self._fake(mode="exit")
        client = providers.MuseAgentClient(endpoint, timeout=10)
        with self.assertRaises(providers.ProviderError) as ctx:
            client.call_tool("muse_status")
        self.assertNotIn("SECRETVALUE", str(ctx.exception))
        self.assertIn("muse-mcp", str(ctx.exception))

    def test_stdio_timeout_kills_server(self):
        endpoint, _log = self._fake(mode="sleep")
        client = providers.MuseAgentClient(endpoint, timeout=0.5)
        with self.assertRaises(providers.ProviderError) as ctx:
            client.call_tool("muse_status")
        self.assertIn("did not answer in time", str(ctx.exception))
        self.assertIsNone(client._proc)


class MuseSetupTest(unittest.TestCase):
    """setup_muse_agent with mocked subprocess/install steps."""

    def setUp(self):
        from swoop.config import Settings
        self.Settings = Settings
        self.tmp = tempfile.mkdtemp(prefix="swoop-muse-setup-")
        self.install_dir = Path(self.tmp) / "share" / "muse-mcp"
        self.exe = self.install_dir / "bin" / "muse-mcp"
        self._env_old = {k: os.environ.get(k) for k in
                         ("XDG_CONFIG_HOME",
                          "SWOOP_MUSE_AGENT_BASE_URL")}
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.tmp) / "config")
        os.environ.pop("SWOOP_MUSE_AGENT_BASE_URL", None)
        self.addCleanup(self._restore_env)
        self.calls = []
        self.doctor = (0, "authenticated ok")
        self.install_rc = 0
        self.npm_rc = 0
        self.status_calls = []

    def _restore_env(self):
        for key, value in self._env_old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _which(self, present):
        return lambda name: (f"/usr/bin/{name}"
                             if name in present else None)

    def _runner(self, argv, capture_output=True, text=True,
                timeout=None):
        import subprocess as sp
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        self.assertIsNotNone(timeout)   # every subprocess bounded
        joined = " ".join(argv)
        if argv[-1:] == ["doctor"]:
            return sp.CompletedProcess(argv, self.doctor[0],
                                       self.doctor[1], "")
        if "npm" in argv[0]:
            return sp.CompletedProcess(argv, self.npm_rc, "", "")
        # venv creation: uv venv <dir> | python -m venv <dir>
        if "venv" in argv:
            bindir = Path(argv[-1]) / "bin"
            bindir.mkdir(parents=True, exist_ok=True)
            for name in ("python", "pip"):
                path = bindir / name
                path.write_text("#!/bin/sh\n", encoding="utf-8")
                path.chmod(0o755)
            return sp.CompletedProcess(argv, 0, "", "")
        if "install" in argv:   # uv pip / pip install git+...
            if self.install_rc == 0:
                self.exe.parent.mkdir(parents=True, exist_ok=True)
                self.exe.write_text("#!/bin/sh\n", encoding="utf-8")
                self.exe.chmod(0o755)
            return sp.CompletedProcess(
                argv, self.install_rc, "",
                "pip boom cookie=hatch_sess=SECRETVALUE"
                if self.install_rc else "")
        raise AssertionError(f"unexpected argv: {joined}")

    def _status(self, endpoint, token):
        self.status_calls.append((endpoint, token))
        return "Muse agent reachable (Fake)"

    def _setup(self, present=("uv", "git", "agent-browser"),
               settings=None, **kwargs):
        from swoop.muse_setup import setup_muse_agent
        progress = []
        result = setup_muse_agent(
            progress.append, install_dir=self.install_dir,
            settings=settings if settings is not None
            else self.Settings(),
            runner=self._runner, which=self._which(set(present)),
            status_fn=self._status, **kwargs)
        self.assertEqual(progress, result.steps)
        return result

    def _preinstall(self):
        self.exe.parent.mkdir(parents=True, exist_ok=True)
        self.exe.write_text("#!/bin/sh\n", encoding="utf-8")
        self.exe.chmod(0o755)

    def test_fresh_install_uv_preserves_thread(self):
        settings = self.Settings(provider="muse-agent:my-thread")
        result = self._setup(settings=settings)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(result.needs_auth)
        self.assertEqual(result.provider, "muse-agent:my-thread")
        self.assertEqual(result.endpoint, f"stdio:{self.exe}")
        self.assertEqual(settings.provider, "muse-agent:my-thread")
        self.assertEqual(
            settings.provider_base_urls["muse-agent"],
            f"stdio:{self.exe}")
        saved = json.loads((Path(self.tmp) / "config" / "swoop"
                            / "config.json").read_text(
                                encoding="utf-8"))
        self.assertEqual(saved["provider"], "muse-agent:my-thread")
        self.assertEqual(saved["provider_base_urls"]["muse-agent"],
                         f"stdio:{self.exe}")
        joined = [" ".join(c) for c in self.calls]
        self.assertTrue(any("uv venv" in c for c in joined))
        self.assertTrue(any(
            "uv pip install" in c and
            "git+https://github.com/kleprevost/muse-mcp.git" in c
            for c in joined))
        self.assertTrue(any(c.endswith("doctor") for c in joined))
        self.assertFalse(any("npm" in c for c in joined))
        self.assertEqual(self.status_calls,
                         [(f"stdio:{self.exe}", "")])

    def test_fresh_install_venv_pip_default_thread(self):
        result = self._setup(present=("git", "agent-browser"))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.provider, "muse-agent:default")
        joined = [" ".join(c) for c in self.calls]
        self.assertTrue(any("-m venv" in c for c in joined))
        self.assertTrue(any("-m pip install" in c for c in joined))

    def test_already_installed_skips_install(self):
        self._preinstall()
        result = self._setup()
        self.assertTrue(result.ok, result.message)
        joined = [" ".join(c) for c in self.calls]
        self.assertFalse(any("install" in c for c in joined))
        self.assertTrue(any("already installed" in s
                            for s in result.steps))

    def test_needs_auth_exact_steps_no_config(self):
        self._preinstall()
        self.doctor = (1, "not authenticated "
                          "cookie=hatch_sess=SECRETVALUE")
        settings = self.Settings(provider="demo:scripted")
        result = self._setup(settings=settings)
        self.assertFalse(result.ok)
        self.assertTrue(result.needs_auth)
        self.assertEqual(settings.provider, "demo:scripted")
        self.assertNotIn("muse-agent",
                         settings.provider_base_urls)
        self.assertFalse((Path(self.tmp) / "config" / "swoop"
                          / "config.json").exists())
        steps = "\n".join(result.next_steps)
        self.assertIn("https://muse.ai", steps)
        self.assertIn("Chrome", steps)
        self.assertIn(f"{self.exe} auth export", steps)
        self.assertIn("setup-muse", steps)
        self.assertIn("agent-browser is already installed", steps)
        blob = steps + result.message + "\n".join(result.steps)
        self.assertNotIn("SECRETVALUE", blob)
        self.assertEqual(self.status_calls, [])

    def test_needs_auth_installs_agent_browser_via_npm(self):
        self._preinstall()
        self.doctor = (1, "authentication required")
        result = self._setup(present=("git", "npm"))
        self.assertTrue(result.needs_auth)
        joined = [" ".join(c) for c in self.calls]
        self.assertTrue(any("npm i -g agent-browser" in c
                            for c in joined))
        self.assertIn("just installed",
                      "\n".join(result.next_steps))

    def test_needs_auth_no_npm(self):
        self._preinstall()
        self.doctor = (1, "not logged in")
        result = self._setup(present=("git",))
        self.assertTrue(result.needs_auth)
        self.assertIn("Install Node.js/npm",
                      "\n".join(result.next_steps))
        self.assertFalse(any("npm" in " ".join(c)
                             for c in self.calls))

    def test_install_failure_plain_and_scrubbed(self):
        self.install_rc = 1
        settings = self.Settings()
        result = self._setup(present=("git", "agent-browser"),
                             settings=settings)
        self.assertFalse(result.ok)
        self.assertFalse(result.needs_auth)
        self.assertIn("installing muse-mcp failed", result.message)
        self.assertNotIn("SECRETVALUE", result.message)
        self.assertEqual(settings.provider, "demo:scripted")

    def test_missing_git_fails_early(self):
        result = self._setup(present=("agent-browser",))
        self.assertFalse(result.ok)
        self.assertIn("git is needed", result.message)
        self.assertEqual(self.calls, [])

    def test_link_test_auth_failure_needs_auth(self):
        self._preinstall()

        def bad_status(endpoint, token):
            raise providers.ProviderError(
                "Muse agent tool failed: not authenticated")
        from swoop.muse_setup import setup_muse_agent
        settings = self.Settings(provider="muse-agent:keep-me")
        result = setup_muse_agent(
            install_dir=self.install_dir, settings=settings,
            runner=self._runner,
            which=self._which({"git", "agent-browser"}),
            status_fn=bad_status)
        self.assertFalse(result.ok)
        self.assertTrue(result.needs_auth)
        # Config was written, so re-running after export finishes.
        self.assertEqual(settings.provider, "muse-agent:keep-me")
        self.assertEqual(result.endpoint, f"stdio:{self.exe}")
        self.assertIn("auth export",
                      "\n".join(result.next_steps))

    def test_preserved_thread_rules(self):
        from swoop.muse_setup import preserved_thread
        self.assertEqual(preserved_thread(
            self.Settings(provider="muse-agent:abc")), "abc")
        self.assertEqual(preserved_thread(
            self.Settings(provider="openai:gpt-5-mini")), "default")
        self.assertEqual(preserved_thread(
            self.Settings(provider="muse-agent:abc"), "xyz"), "xyz")

    def test_catalog_stdio_needs_no_token(self):
        from swoop.provider_catalog import check_provider
        seen = []

        def agent_status(base, key):
            seen.append((base, key))
            return "Muse agent reachable"
        result = check_provider(
            "muse-agent", key="tok-secret",
            base_url="stdio:/opt/venv/bin/muse-mcp",
            agent_status=agent_status)
        self.assertTrue(result.ok)
        # Token dropped for stdio, never forwarded.
        self.assertEqual(seen, [("stdio:/opt/venv/bin/muse-mcp", "")])
        # Default endpoint is local stdio, not anyone's server.
        self.assertEqual(providers.DEFAULT_BASE["muse-agent"],
                         "stdio")

    def test_cli_setup_muse(self):
        from swoop import cli, muse_setup
        args = cli.build_parser().parse_args(
            ["setup-muse", "--thread", "abc", "--update"])
        self.assertEqual((args.thread, args.update), ("abc", True))
        original = muse_setup.setup_muse_agent
        try:
            muse_setup.setup_muse_agent = lambda **kw: \
                muse_setup.SetupResult(
                    ok=True, message="ready",
                    provider="muse-agent:abc",
                    endpoint="stdio:/x/muse-mcp")
            self.assertEqual(cli.cmd_setup_muse(args), 0)
            muse_setup.setup_muse_agent = lambda **kw: \
                muse_setup.SetupResult(
                    ok=False, needs_auth=True, message="login",
                    next_steps=["step one"])
            self.assertEqual(cli.cmd_setup_muse(args), 1)
        finally:
            muse_setup.setup_muse_agent = original
