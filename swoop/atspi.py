"""AT-SPI accessibility elements: list, press, focus, insert text.

This powers Background mode (act inside the target app, pointer never
moves) and the numbered #N elements offered to the planner each turn.
Password field values are never read; elements are re-verified (same
role/name/bounds) immediately before acting, and we refuse if changed.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

MAX_ELEMENTS = 60
# Hard budgets: a loaded web page exposes a huge accessibility tree and
# every node is a D-Bus round-trip. Unbounded, one walk took ~70s on a
# real desktop (the whole 95s github run was mostly this). Elements are
# a planner aid, never worth seconds: stop at the budget and return
# what we have.
TIME_BUDGET_S = 0.8
MAX_NODES = 1500
INTERESTING_ROLES = {
    "push button", "toggle button", "check box", "radio button", "link",
    "text", "entry", "password text", "combo box", "menu item", "tab",
    "list item", "tree item", "slider", "spin button", "switch",
}


@dataclass
class Element:
    index: int
    role: str
    name: str
    x: int
    y: int
    w: int
    h: int
    app: str = ""
    _obj: object = None          # live AT-SPI object (not serialized)

    def label(self, scale_x: float = 1.0, scale_y: float = 1.0,
              origin_x: int = 0, origin_y: int = 0) -> str:
        name = self.name or "(unnamed)"
        return (f"#{self.index} {self.role} \"{name}\" "
                f"at {round((self.x - origin_x) * scale_x)},"
                f"{round((self.y - origin_y) * scale_y)} "
                f"{round(self.w * scale_x)}x{round(self.h * scale_y)}")

    def same_as(self, other: "Element") -> bool:
        return (self.role == other.role and self.name == other.name
                and abs(self.x - other.x) <= 2 and abs(self.y - other.y) <= 2
                and abs(self.w - other.w) <= 2 and abs(self.h - other.h) <= 2)


def _atspi():
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    return Atspi


def available() -> bool:
    try:
        _atspi()
        return True
    except Exception:
        return False


def focused_app_name() -> str:
    if not available():
        return ""
    try:
        Atspi = _atspi()
        desktop = Atspi.get_desktop(0)
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app and app.get_state_set().contains(Atspi.StateType.ACTIVE):
                return app.get_name() or ""
    except Exception:
        pass
    return ""


def list_apps() -> list[str]:
    if not available():
        return []
    try:
        Atspi = _atspi()
        desktop = Atspi.get_desktop(0)
        return [desktop.get_child_at_index(i).get_name() or ""
                for i in range(desktop.get_child_count())]
    except Exception:
        return []


def list_elements(target_app: str = "",
                  limit: int = MAX_ELEMENTS,
                  time_budget_s: float = TIME_BUDGET_S,
                  max_nodes: int = MAX_NODES) -> list[Element]:
    """Walk accessibility trees (bounded by elements, nodes AND time).
    Only the focused app and the shell are walked unless a target app
    is named; duplicates (same app/role/name, e.g. a dock mirrored on
    two monitors) are listed once."""
    if not available():
        return []
    deadline = time.monotonic() + max(0.05, time_budget_s)
    Atspi = _atspi()
    desktop = Atspi.get_desktop(0)
    roots = []
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app is None:
            continue
        name = app.get_name() or ""
        if target_app and target_app.lower() not in name.lower():
            continue
        roots.append((name, app))
    if not target_app:
        focused = focused_app_name()

        def rank(item):
            name = item[0]
            if focused and name == focused:
                return 0
            if name in ("gnome-shell", "plasmashell"):
                return 1
            return 2

        roots.sort(key=rank)
        # Walking every app on the desktop is the slow path (dozens of
        # apps, huge web trees). Focused app + shell is where the
        # planner can act; if focus is unknown, shell only.
        keep = [r for r in roots
                if (focused and r[0] == focused)
                or r[0] in ("gnome-shell", "plasmashell")]
        roots = keep or roots[:1]
    elements: list[Element] = []
    seen: set = set()
    nodes = 0
    for app_name, root in roots:
        if len(elements) >= limit or time.monotonic() > deadline:
            break
        # Breadth-first within one app, apps in rank order.
        queue = deque([(root, 0)])
        while queue and len(elements) < limit:
            nodes += 1
            if nodes > max_nodes:
                return elements
            if nodes % 32 == 0 and time.monotonic() > deadline:
                return elements
            obj, depth = queue.popleft()
            try:
                role = (obj.get_role_name() or "").lower()
                states = obj.get_state_set()
                showing = states.contains(Atspi.StateType.SHOWING)
                if role in INTERESTING_ROLES and showing:
                    comp = obj.get_component_iface()
                    x = y = w = h = 0
                    if comp is not None:
                        rect = comp.get_extents(Atspi.CoordType.SCREEN)
                        x, y, w, h = (rect.x, rect.y,
                                      rect.width, rect.height)
                    name = (obj.get_name() or "")[:80]
                    # Skip tiny unnamed text (top-bar clock/labels);
                    # keep large unnamed text areas (documents).
                    tiny_text = role == "text" and not name.strip() \
                        and w < 200 and h < 100
                    key = (app_name, role, name)
                    if not tiny_text and w > 0 and h > 0 and not (
                            name.strip() and key in seen):
                        seen.add(key)
                        elements.append(Element(
                            index=len(elements) + 1, role=role,
                            name=name, x=x, y=y, w=w, h=h,
                            app=app_name, _obj=obj))
                if depth < 12:
                    for i in range(min(obj.get_child_count(), 200)):
                        child = obj.get_child_at_index(i)
                        if child is not None:
                            queue.append((child, depth + 1))
            except Exception:
                continue
    return elements


def _reverify(element: Element, target_app: str) -> Element | None:
    """Re-list and find the same element; None if it changed/vanished."""
    for fresh in list_elements(target_app):
        if fresh.index == element.index and element.same_as(fresh):
            return fresh
    return None


class ElementChanged(RuntimeError):
    pass


def _grab_focus(comp) -> bool:
    try:
        return bool(comp.grab_focus())
    except Exception:
        return False


def press_element(element: Element, target_app: str = "") -> str:
    fresh = _reverify(element, target_app)
    if fresh is None:
        raise ElementChanged(
            f"element #{element.index} changed or vanished; refusing")
    Atspi = _atspi()
    action = fresh._obj.get_action_iface()
    if action is not None and action.get_n_actions() > 0:
        # Prefer a click/press/activate/toggle action when named.
        chosen = 0
        for i in range(action.get_n_actions()):
            if action.get_action_name(i).lower() in (
                    "click", "press", "activate", "toggle", "jump"):
                chosen = i
                break
        if action.do_action(chosen):
            return f"pressed {fresh.label()}"
    comp = fresh._obj.get_component_iface()
    if comp is not None and _grab_focus(comp):
        return f"focused {fresh.label()} (no press action exposed)"
    raise ElementChanged(f"element #{element.index} exposes no action")


def focus_element(element: Element, target_app: str = "") -> str:
    fresh = _reverify(element, target_app)
    if fresh is None:
        raise ElementChanged(
            f"element #{element.index} changed or vanished; refusing")
    comp = fresh._obj.get_component_iface()
    if comp is not None and _grab_focus(comp):
        return f"focused {fresh.label()}"
    raise ElementChanged(f"element #{element.index} cannot take focus")


def insert_text(element: Element, text: str, target_app: str = "") -> str:
    if element.role == "password text":
        raise ElementChanged("refusing to type into a password field")
    fresh = _reverify(element, target_app)
    if fresh is None:
        raise ElementChanged(
            f"element #{element.index} changed or vanished; refusing")
    editable = fresh._obj.get_editable_text_iface()
    if editable is not None:
        comp = fresh._obj.get_component_iface()
        if comp is not None:
            _grab_focus(comp)
        if editable.insert_text(0, text, len(text)):
            return f"inserted text into {fresh.label()}"
    raise ElementChanged(
        f"element #{element.index} does not accept inserted text")
