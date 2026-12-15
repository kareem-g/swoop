"""AT-SPI accessibility elements: list, press, focus, insert text.

This powers Background mode (act inside the target app, pointer never
moves) and the numbered #N elements offered to the planner each turn.
Password field values are never read; elements are re-verified (same
role/name/bounds) immediately before acting, and we refuse if changed.
"""
from __future__ import annotations

from dataclasses import dataclass

MAX_ELEMENTS = 60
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

    def label(self) -> str:
        name = self.name or "(unnamed)"
        return (f"#{self.index} {self.role} \"{name}\" "
                f"at {self.x},{self.y} {self.w}x{self.h}")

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
                  limit: int = MAX_ELEMENTS) -> list[Element]:
    """Walk the target app's accessibility tree (bounded, shallow-first)."""
    if not available():
        return []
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
    elements: list[Element] = []
    queue = [(name, root, 0) for name, root in roots]
    while queue and len(elements) < limit:
        app_name, obj, depth = queue.pop(0)
        try:
            role = (obj.get_role_name() or "").lower()
            states = obj.get_state_set()
            showing = states.contains(Atspi.StateType.SHOWING)
            if role in INTERESTING_ROLES and showing:
                comp = obj.get_component_iface()
                x = y = w = h = 0
                if comp is not None:
                    rect = comp.get_extents(Atspi.CoordType.SCREEN)
                    x, y, w, h = rect.x, rect.y, rect.width, rect.height
                if w > 0 and h > 0:
                    elements.append(Element(
                        index=len(elements) + 1, role=role,
                        name=(obj.get_name() or "")[:80],
                        x=x, y=y, w=w, h=h, app=app_name, _obj=obj))
            if depth < 12:
                for i in range(min(obj.get_child_count(), 200)):
                    child = obj.get_child_at_index(i)
                    if child is not None:
                        queue.append((app_name, child, depth + 1))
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
    if comp is not None and comp.grab_focus():
        return f"focused {fresh.label()} (no press action exposed)"
    raise ElementChanged(f"element #{element.index} exposes no action")


def focus_element(element: Element, target_app: str = "") -> str:
    fresh = _reverify(element, target_app)
    if fresh is None:
        raise ElementChanged(
            f"element #{element.index} changed or vanished; refusing")
    comp = fresh._obj.get_component_iface()
    if comp is not None and comp.grab_focus():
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
            comp.grab_focus()
        if editable.insert_text(0, text, len(text)):
            return f"inserted text into {fresh.label()}"
    raise ElementChanged(
        f"element #{element.index} does not accept inserted text")
