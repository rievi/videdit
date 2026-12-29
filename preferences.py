"""Browsing defaults and per-project overrides."""

from dataclasses import dataclass, field
from enum import Enum
import json
import os
from pathlib import Path

from timeline import SECOND, write_json

NORMAL_SPEED_STEPS = 20
DEFAULT_PREVIEW_SIZE = (768, 432)
PREVIEW_SIZES = ((320, 180), (640, 360), DEFAULT_PREVIEW_SIZE, (854, 480),
                 (960, 540), (1280, 720), (1920, 1080))


def playback_speed_text(steps):
    whole, hundredths = divmod(steps * 5, 100)
    return f"{whole}.{hundredths:02d}"


def parse_playback_speed(value):
    whole, _, fraction = value.strip().removesuffix("×").partition(".")
    digits = whole + fraction
    if not digits.isascii() or not digits.isdecimal() or len(fraction.rstrip("0")) > 2:
        raise ValueError("Enter a positive multiplier in steps of 0.05.")
    hundredths = int(whole or "0") * 100 + int(fraction[:2].ljust(2, "0"))
    steps, remainder = divmod(hundredths, 5)
    if not steps or remainder:
        raise ValueError("Enter a positive multiplier in steps of 0.05.")
    return steps


class BrowseMode(Enum):
    KEYFRAMES = "Keyframes"
    FRAMES = "All frames"
    SECONDS = "Whole seconds"


class RulerSnap(Enum):
    NONE = "None"
    KEYFRAMES = "Keyframes"
    SECONDS = "Seconds"


class PreviewBackend(Enum):
    PYAV = "PyAV"
    MEDIA_FOUNDATION = "Media Foundation"


@dataclass(frozen=True)
class ArrowSkip:
    """A skip stored as microseconds or as a count of browse points."""

    amount: int
    time_based: bool = True

    @property
    def value(self):
        if not self.time_based:
            return str(self.amount)
        whole, fraction = divmod(self.amount, SECOND)
        return f"{whole}.{fraction:06d}".rstrip("0") if fraction else str(whole)

    def label(self, mode):
        unit = "s" if self.time_based else ("KF" if mode is BrowseMode.KEYFRAMES else "fr")
        return f"{self.value} {unit}"

    def to_data(self):
        return {"seconds_us" if self.time_based else "frames": self.amount}

    @classmethod
    def from_data(cls, data, mode):
        if not isinstance(data, dict):
            return None
        seconds = data.get("seconds_us")
        if type(seconds) is int and seconds > 0:
            if mode is not BrowseMode.SECONDS or seconds % SECOND == 0:
                return cls(seconds)
        frames = data.get("frames")
        if mode is not BrowseMode.SECONDS and type(frames) is int and frames > 0:
            return cls(frames, time_based=False)
        return None


@dataclass
class BrowsePreferences:
    mode: BrowseMode = BrowseMode.KEYFRAMES
    snap_edges: bool = True
    skips: dict[BrowseMode, dict[str, ArrowSkip]] = field(default_factory=lambda: {
        mode: {"arrow": ArrowSkip(SECOND), "shift_arrow": ArrowSkip(5 * SECOND)}
        for mode in BrowseMode
    })
    ruler_snap: RulerSnap = RulerSnap.NONE
    preview_backend: PreviewBackend = PreviewBackend.PYAV
    preview_speed_steps: int = NORMAL_SPEED_STEPS
    preview_size: tuple[int, int] = DEFAULT_PREVIEW_SIZE

    @property
    def active_skips(self):
        return self.skips[self.mode]

    @property
    def pointer_mode(self):
        if self.ruler_snap is RulerSnap.KEYFRAMES:
            return BrowseMode.KEYFRAMES
        if self.ruler_snap is RulerSnap.SECONDS:
            return BrowseMode.SECONDS
        return self.mode

    def to_data(self):
        return {
            "browse_mode": self.mode.name.lower(),
            "snap_edges": self.snap_edges,
            "ruler_snap": self.ruler_snap.name.lower(),
            "preview_backend": self.preview_backend.name.lower(),
            "preview_speed_steps": self.preview_speed_steps,
            "preview_size": list(self.preview_size),
            "skips": {mode.name.lower(): {name: skip.to_data() for name, skip in shortcuts.items()}
                      for mode, shortcuts in self.skips.items()},
        }

    def apply(self, data):
        if not isinstance(data, dict):
            return
        selected_mode = data.get("browse_mode")
        snap_edges = data.get("snap_edges")
        if type(snap_edges) is bool:
            self.snap_edges = snap_edges
        selected_snap = data.get("ruler_snap")
        for snap in RulerSnap:
            if selected_snap == snap.name.lower():
                self.ruler_snap = snap
                break
        selected_backend = data.get("preview_backend")
        for backend in PreviewBackend:
            if selected_backend == backend.name.lower():
                self.preview_backend = backend
                break
        speed = data.get("preview_speed_steps")
        if type(speed) is int and speed >= 1:
            self.preview_speed_steps = speed
        size = data.get("preview_size")
        if (isinstance(size, list) and all(type(value) is int for value in size)
                and tuple(size) in PREVIEW_SIZES):
            self.preview_size = tuple(size)
        saved_skips = data.get("skips")
        for mode, shortcuts in self.skips.items():
            key = mode.name.lower()
            if selected_mode == key:
                self.mode = mode
            per_mode = saved_skips.get(key) if isinstance(saved_skips, dict) else None
            if not isinstance(per_mode, dict):
                continue
            for name in shortcuts:
                saved = per_mode.get(name)
                if name == "shift_arrow" and name not in per_mode:
                    saved = per_mode.get("ctrl_arrow")
                skip = ArrowSkip.from_data(saved, mode)
                if skip is not None:
                    shortcuts[name] = skip


def preferences_path():
    directory = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CONFIG_HOME")
    base = Path(directory) if directory else Path.home() / ".config"
    return base / "VidEdit" / "preferences.json"


def load_preferences(path):
    preferences = BrowsePreferences()
    try:
        preferences.apply(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return preferences


def save_preferences(path, preferences):
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, preferences.to_data())
