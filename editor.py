"""Run with `python editor.py`. Video/audio decoding and export use FFmpeg."""

from bisect import bisect_left, bisect_right
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from math import ceil
import os
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event
from time import monotonic
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import pygame

from media import RENDER_FORMATS, index_frames, micros, probe, render
from preferences import (PREVIEW_SIZES, ArrowSkip, BrowseMode, PreviewBackend, RulerSnap, load_preferences,
                         parse_playback_speed, playback_speed_text, preferences_path, save_preferences)
from preview import AUDIO_RATE, PlaybackRequest, Preview
from timeline import (BrowsePoints, CATEGORIES, Clip, SECOND, Timeline, load_project, nearest_point,
                      save_project, timecode)


BG = "#10151d"
PANEL = "#181f2a"
SURFACE = "#202a37"
BORDER = "#303d4e"
TEXT = "#edf4fc"
MUTED = "#a0b1c6"
ACCENT = "#70e2ca"
ERROR = "#ffafaa"
CLIP_COLORS = ("#254d61", "#354466", "#414069", "#405345", "#624755")
PROJECT_EXT = ".vedit"
EDGE_PIXELS = 8


class ArrowSkipDialog(simpledialog.Dialog):
    def __init__(self, parent, title, skip, mode):
        self.skip = skip
        self.frame_unit = "Keyframes" if mode is BrowseMode.KEYFRAMES else "Frames"
        super().__init__(parent, title)

    def body(self, master):
        ttk.Label(master, text="Skip length").grid(row=0, column=0, sticky="w", padx=6)
        entry = ttk.Entry(master, width=12)
        entry.grid(row=0, column=1, sticky="w", padx=6)
        entry.insert(0, self.skip.value)
        entry.selection_range(0, tk.END)
        self.amount = entry
        self.unit = tk.StringVar(self, "seconds" if self.skip.time_based else "frames")
        ttk.Radiobutton(master, text=self.frame_unit, variable=self.unit, value="frames").grid(
            row=1, column=0, sticky="w", padx=6, pady=(8, 0))
        ttk.Radiobutton(master, text="Seconds", variable=self.unit, value="seconds").grid(
            row=1, column=1, sticky="w", padx=6, pady=(8, 0))
        return entry

    def validate(self):
        time_based = self.unit.get() == "seconds"
        try:
            amount = micros(self.amount.get()) if time_based else int(self.amount.get())
        except (ValueError, ArithmeticError):
            amount = None
        if amount is None or amount < 1:
            message = ("Enter a time of at least 0.000001 seconds." if time_based
                       else "Enter a positive whole number of frames.")
            messagebox.showwarning("Invalid skip length", message, parent=self)
            return False
        self.result = amount, time_based
        return True


class PreviewResolutionDialog(simpledialog.Dialog):
    def __init__(self, parent, size):
        self.size = size
        super().__init__(parent, "Preview resolution")

    def body(self, master):
        ttk.Label(master, text="Preview resolution").grid(row=0, column=0, sticky="w", padx=6)
        self.combo = ttk.Combobox(master, state="readonly", width=18,
                                  values=[f"{w} × {h} ({h}p)" for w, h in PREVIEW_SIZES])
        self.combo.grid(row=0, column=1, sticky="w", padx=6)
        self.combo.current(PREVIEW_SIZES.index(self.size))
        return self.combo

    def apply(self):
        self.result = PREVIEW_SIZES[self.combo.current()]


@dataclass
class Button:
    rect: pygame.Rect
    label: str
    action: object
    enabled: bool


@dataclass
class TrimDrag:
    index: int
    left: bool
    x: int
    original: Clip
    draft: Clip
    offset: int = 0


@dataclass
class IndexJob:
    path: Path
    future: Future
    updates: SimpleQueue
    cancelled: Event
    status: str = "Starting frame index"

    def cancel(self):
        self.cancelled.set()
        self.future.cancel()


class Editor:
    def __init__(self):
        pygame.mixer.pre_init(AUDIO_RATE, -16, 2, 1024, allowedchanges=0)
        pygame.init()
        self.screen = pygame.display.set_mode((1200, 740), pygame.RESIZABLE)
        pygame.display.set_caption("VidEdit")
        self.font = pygame.font.SysFont("Segoe UI,Arial", 16)
        self.small = pygame.font.SysFont("Segoe UI,Arial", 13)
        self.heading = pygame.font.SysFont("Segoe UI,Arial", 19, bold=True)
        self.mono = pygame.font.SysFont("Consolas,Courier New", 16)
        self.preview = Preview()
        self.timeline = Timeline()
        self.input_focus = False
        self.project = None
        self.source = self.selected = None
        self.position = self.scroll = 0
        self.preview_motion = "arrow", 1
        self.preferences_path = preferences_path()
        self.preferences = load_preferences(self.preferences_path)
        self.preview.set_size(self.preferences.preview_size)
        self.playing = self.played_to_end = False
        self.play_start = self.play_end = 0
        self.drag = self.drop_slot = None
        self.trim_drag = self.trim_x = None
        self.scrub_x = None
        self.next_edge_pan = 0.0
        self.view_start = 0
        self.view_span = None
        self.visible_duration = 1
        self.running = True
        self.popup = None
        self.buttons = []
        self.notify("Import videos to start. Drag a file onto the timeline or click Add to timeline.")
        self.progress = SimpleQueue()
        self.workers = ThreadPoolExecutor(max_workers=1)
        self.render_job = None
        self.cancel_render = Event()
        self.index_workers = ThreadPoolExecutor(max_workers=1)
        self.index_job = None
        self.frame_indexes = {}
        self.index_errors = {}
        self.initial_preview = None
        self.browse_clip_list = None
        self.browse_cache = {}

    def root(self):
        if self.popup is None:
            self.popup = tk.Tk()
            self.popup.withdraw()
            self.popup.attributes("-topmost", True)
        return self.popup

    def notify(self, text, error=False, dialog=False):
        message = " ".join(text.splitlines())
        self.status = f"[{datetime.now():%H:%M:%S}] {message}"
        self.error = error
        if dialog:
            messagebox.showerror("VidEdit", text, parent=self.root())

    def set_arrow_skip(self, shift=False):
        self.pause()
        shortcut = "Shift+Arrow" if shift else "Arrow"
        title = f"{shortcut} skip"
        mode = self.preferences.mode
        skips = self.preferences.active_skips
        name = "shift_arrow" if shift else "arrow"
        skip = skips[name]
        if mode is BrowseMode.SECONDS:
            count = simpledialog.askinteger(title, "Skip length in whole seconds",
                                            initialvalue=skip.amount // SECOND, minvalue=1, parent=self.root())
            if count is None:
                return
            skips[name] = ArrowSkip(count * SECOND)
        else:
            dialog = ArrowSkipDialog(self.root(), title, skip, mode)
            if dialog.result is None:
                return
            skips[name] = ArrowSkip(*dialog.result)
        self.save_browsing_defaults()
        if not self.playing:
            self.refresh_preview()

    def save_browsing_defaults(self):
        if self.project is None:
            try:
                save_preferences(self.preferences_path, self.preferences)
            except OSError as error:
                self.notify(f"Could not save browsing defaults. {error}", error=True)

    def cycle_browse_mode(self):
        modes = tuple(BrowseMode)
        self.preferences.mode = modes[(modes.index(self.preferences.mode) + 1) % len(modes)]
        self.save_browsing_defaults()
        if not self.playing:
            self.refresh_preview()

    def toggle_snap(self):
        self.preferences.snap_edges = not self.preferences.snap_edges
        self.save_browsing_defaults()

    def toggle_preview_backend(self):
        self.preferences.preview_backend = (PreviewBackend.MEDIA_FOUNDATION
                                            if self.preferences.preview_backend is PreviewBackend.PYAV
                                            else PreviewBackend.PYAV)
        self.save_browsing_defaults()
        if not self.playing:
            self.refresh_preview()

    def set_preview_speed(self, steps):
        if steps < 1 or steps == self.preferences.preview_speed_steps:
            return
        self.preferences.preview_speed_steps = steps
        self.save_browsing_defaults()
        if self.playing:
            self.play_span(self.position)
        else:
            self.refresh_preview()

    def edit_preview_speed(self):
        resume = self.playing
        self.pause()
        value = simpledialog.askstring("Preview speed", "Multiplier in steps of 0.05",
                                       initialvalue=playback_speed_text(self.preferences.preview_speed_steps),
                                       parent=self.root())
        if value is not None:
            try:
                self.set_preview_speed(parse_playback_speed(value))
            except ValueError:
                self.notify("Enter a positive preview speed in steps of 0.05.", error=True)
        if resume:
            self.toggle_play()

    def choose_preview_size(self):
        resume = self.playing
        self.pause()
        dialog = PreviewResolutionDialog(self.root(), self.preferences.preview_size)
        if dialog.result is not None and dialog.result != self.preferences.preview_size:
            self.preferences.preview_size = dialog.result
            self.preview.set_size(dialog.result)
            self.save_browsing_defaults()
            if not resume:
                self.refresh_preview()
        if resume:
            self.toggle_play()

    def cycle_ruler_snap(self):
        options = tuple(RulerSnap)
        self.preferences.ruler_snap = options[(options.index(self.preferences.ruler_snap) + 1) % len(options)]
        self.save_browsing_defaults()
        if not self.playing:
            self.refresh_preview()

    @property
    def inputs(self):
        return self.timeline.inputs

    @property
    def media(self):
        return self.timeline.media

    def active_sources(self):
        return set(self.inputs) | {clip.source for clip in self.timeline.clips}

    def discard_indexes(self, paths):
        if paths:
            if self.index_job is not None and self.index_job.path in paths:
                self.index_job.cancel()
            for path in paths:
                self.frame_indexes.pop(path, None)
                self.index_errors.pop(path, None)
            self.browse_cache.clear()
            self.preview.discard(paths)

    def poll_indexes(self):
        timeline_sources = dict.fromkeys(clip.source for clip in self.timeline.clips)
        job = self.index_job
        if job is not None and job.future.done():
            self.index_job = None
            if not job.cancelled.is_set():
                self.finish_index(job, job.path in timeline_sources)

        finished = self.frame_indexes.keys() | self.index_errors.keys()
        timeline_next = next((path for path in timeline_sources if path not in finished), None)
        job = self.index_job
        if job is not None:
            if timeline_next is not None and job.path not in timeline_sources:
                job.cancel()
            if job.cancelled.is_set():
                return
            try:
                while True:
                    job.status = job.updates.get_nowait()
            except Empty:
                pass
            return

        path = timeline_next or next((path for path in self.inputs if path not in finished), None)
        if path is not None:
            updates, cancelled = SimpleQueue(), Event()
            future = self.index_workers.submit(index_frames, self.media[path], cancelled, updates.put)
            self.index_job = IndexJob(path, future, updates, cancelled)

    def finish_index(self, job, on_timeline):
        path = job.path
        try:
            self.frame_indexes[path] = job.future.result()
        except (OSError, ValueError, RuntimeError) as error:
            self.index_errors[path] = str(error)
            self.notify(f"Could not index {path.name}. {error}", error=True)
            return
        if on_timeline and path != self.initial_preview:
            self.notify(f"Finished indexing {path.name}.")
        self.browse_cache.clear()
        if self.scrub_x is not None and on_timeline:
            self.scrub_to(self.scrub_x)
        if not self.playing:
            current = self.timeline.at(min(self.position, self.timeline.duration - 1))
            if on_timeline or path == (current[1].source if current is not None else self.source):
                self.refresh_preview()

    def browse_points(self, keyframes):
        if self.browse_clip_list is not self.timeline.clips:
            self.browse_clip_list = self.timeline.clips
            self.browse_cache.clear()
        if keyframes not in self.browse_cache:
            self.browse_cache[keyframes] = BrowsePoints(self.timeline, self.frame_indexes, keyframes)
        return self.browse_cache[keyframes]

    @property
    def project_media(self):
        return self.media[self.timeline.clips[0].source] if self.timeline.clips else None

    def can_add(self, path):
        project = self.project_media
        if project is None or path == project.path:
            return True
        source = self.media[path]
        return (source.resolution == project.resolution and source.frame_rate is not None
                and source.frame_rate == project.frame_rate)

    def import_files(self):
        self.pause()
        paths = filedialog.askopenfilenames(parent=self.root(), title="Import video files",
                                            filetypes=[("Video files", "*.mkv *.mp4 *.mov *.webm *.avi *.m4v *.ts *.mts *.m2ts"),
                                                       ("All files", "*.*")])
        failures = []
        media = self.media.copy()
        inputs = dict.fromkeys(self.inputs)
        for path in paths:
            path = Path(path).resolve()
            try:
                if path not in inputs and not any(clip.source == path for clip in self.timeline.clips):
                    media[path] = probe(path)
                inputs[path] = None
                self.index_errors.pop(path, None)
                self.source = path
                self.input_focus = True
            except (OSError, ValueError, RuntimeError) as error:
                failures.append(f"{path.name}\n{error}")
        if paths:
            self.timeline.commit(inputs=inputs, media=media)
            self.refresh_preview()
        if failures:
            self.notify("\n\n".join(failures), error=True, dialog=True)
        elif paths:
            self.notify(f"Selected {self.source.name}. Drag it to the timeline or click Add to timeline.")

    def add(self, path=None, slot=None):
        path = self.source if path is None else path
        if path not in self.inputs:
            return
        if not self.can_add(path):
            self.notify(f"{path.name} is {self.media[path].video_format}. "
                        f"The project requires {self.project_media.video_format}.", error=True)
            return
        self.index_errors.pop(path, None)
        slot = len(self.timeline.clips) if slot is None else slot
        self.selected = self.timeline.add(Clip(path, 0, self.media[path].duration), slot)
        self.input_focus = False
        self.refresh_preview()
        if self.preview.still is not None and self.preview.still[0] == path:
            if path not in self.frame_indexes or self.preview.loading:
                self.initial_preview = path
        self.notify(f"Added {path.name} to the timeline.")

    def split(self):
        self.pause()
        hit = self.timeline.at(self.position)
        if hit is None or self.position == hit[2]:
            self.notify("Move the playhead inside a clip to split it.")
            return
        _, clip, start = hit
        position = self.position
        source_position = clip.start + position - start
        frame_index = self.frame_indexes.get(clip.source)
        snap = self.preferences.ruler_snap
        on_second = snap is RulerSnap.SECONDS and position % SECOND == 0
        on_keyframe = (snap is RulerSnap.KEYFRAMES and frame_index is not None
                       and nearest_point(frame_index.keyframes, source_position) == source_position)
        if not (on_second or on_keyframe):
            if self.preferences.mode is BrowseMode.SECONDS:
                position = position // SECOND * SECOND
            else:
                if frame_index is None:
                    self.notify(self.index_errors.get(clip.source, "Indexing frames for this clip…"), error=True)
                    return
                points = frame_index.frames
                point = bisect_right(points, source_position) - 1
                position = start + points[point] - clip.start if point >= 0 else start
        index = self.timeline.split(max(start, position))
        if index is None:
            self.notify("Move the playhead inside a clip to split it.")
            return
        self.position = position
        self.selected = index
        self.input_focus = False
        self.refresh_preview()
        self.notify(f"Split at {timecode(self.position, True)}.")

    def delete(self):
        if self.selected is None:
            return
        previous_clips = self.timeline.clips
        path = previous_clips[self.selected].source
        self.timeline.delete(self.selected)
        if path not in self.active_sources():
            self.discard_indexes({path})
        self.selected = None
        self.input_focus = False
        self.refresh_after_ripple(previous_clips)
        self.notify("Clip deleted. The remaining clips shifted together.")

    def delete_input(self):
        path = self.source
        if path not in self.inputs:
            return
        media = self.media.copy()
        del media[path]
        previous_clips = self.timeline.clips
        clips = tuple(clip for clip in previous_clips if clip.source != path)
        removed_clips = len(previous_clips) - len(clips)
        self.timeline.commit(clips, inputs=(source for source in self.inputs if source != path), media=media)
        self.discard_indexes({path})
        self.source = None
        self.selected = None
        self.input_focus = True
        self.drag = self.drop_slot = self.trim_drag = self.trim_x = self.scrub_x = None
        self.refresh_after_ripple(previous_clips)
        if removed_clips:
            label = "clip" if removed_clips == 1 else "clips"
            self.notify(f"Removed {path.name} and its {removed_clips} timeline {label}.")
        else:
            self.notify(f"Removed {path.name} from Input files.")

    def change_category(self, step, index=None):
        index = self.selected if index is None else index
        if index is None:
            return
        current = self.timeline.clips[index].category
        category = CATEGORIES[(CATEGORIES.index(current) + step) % len(CATEGORIES)]
        self.timeline.categorize(index, category)

    def history(self, redo=False):
        if not (self.timeline.future if redo else self.timeline.past):
            return
        old_inputs = self.inputs
        old_sources = self.active_sources()
        previous_clips = self.timeline.clips
        if redo:
            self.timeline.redo()
        else:
            self.timeline.undo()
        self.discard_indexes(old_sources - self.active_sources())
        if self.inputs != old_inputs:
            restored = next((path for path in self.inputs if path not in old_inputs), None)
            if restored is not None or self.source not in self.inputs:
                self.source = restored or next(iter(self.inputs), None)
            self.input_focus = True
        self.selected = None
        self.drag = self.drop_slot = self.trim_drag = self.trim_x = self.scrub_x = None
        self.refresh_after_ripple(previous_clips)
        self.notify("Edit redone." if redo else "Edit undone.")

    def refresh_after_ripple(self, previous_clips):
        previous_position = self.position
        self.position = self.timeline.playhead_after_ripple(previous_position, previous_clips)
        self.refresh_preview()
        if self.position != previous_position:
            self.follow_playhead(self.position)

    def save(self):
        self.pause()
        path = self.project
        if path is None:
            name = filedialog.asksaveasfilename(parent=self.root(), title="Save project",
                                               defaultextension=PROJECT_EXT,
                                               filetypes=[("VidEdit project", f"*{PROJECT_EXT}")])
            if not name:
                return
            path = Path(name).resolve()
        try:
            if path in self.media:
                raise ValueError("Choose a project path different from your source files.")
            self.poll_indexes()
            save_project(path, self.inputs, self.timeline.clips, self.position, self.preferences,
                         frame_indexes=self.frame_indexes)
            self.project = path
            self.notify(f"Saved {path.name}.")
        except (OSError, ValueError) as error:
            self.notify(str(error), error=True, dialog=True)

    def load(self):
        self.pause()
        name = filedialog.askopenfilename(parent=self.root(), title="Open project",
                                          filetypes=[("VidEdit project", f"*{PROJECT_EXT}"),
                                                     ("All files", "*.*")])
        if not name:
            return
        path = Path(name).resolve()
        preferences = load_preferences(self.preferences_path)
        indexes = {}
        try:
            _, self.timeline, self.position, _ = load_project(path, probe, preferences=preferences,
                                                              frame_indexes=indexes)
        except (OSError, ValueError, RuntimeError) as error:
            self.notify(str(error), error=True, dialog=True)
            return
        self.project = path
        self.preferences = preferences
        self.preview_motion = "arrow", 1
        self.source = next(iter(self.inputs), None)
        self.input_focus = not self.timeline.clips
        self.selected = None
        self.scroll = 0
        if self.index_job is not None:
            self.index_job.cancel()
        self.index_errors.clear()
        self.frame_indexes = indexes
        self.browse_cache.clear()
        self.initial_preview = None
        self.drag = self.drop_slot = self.trim_drag = self.trim_x = self.scrub_x = None
        self.preview.stop(clear=True)
        self.preview.stills.clear()
        self.preview.set_size(self.preferences.preview_size)
        self.set_view(0)
        self.refresh_preview()
        self.notify(f"Opened {path.name}.")

    def start_render(self):
        if not self.timeline.clips or self.render_job is not None:
            return
        self.pause()
        name = filedialog.asksaveasfilename(parent=self.root(), title="Render video",
                                           defaultextension="", initialfile="export",
                                           filetypes=[(label, f"*{suffix}") for suffix, label in RENDER_FORMATS.items()])
        if not name:
            return
        path = Path(name).resolve()
        if path.suffix.lower() not in RENDER_FORMATS:
            self.notify("Use an .mkv or .mp4 output filename.", error=True, dialog=True)
            return
        self.notify("Preparing stream-copy export…")
        self.render_job = self.workers.submit(render, self.timeline.clips, self.media.copy(), path,
                                              self.progress.put, self.cancel_render)

    def poll_render(self):
        if self.render_job is None:
            return
        try:
            while True:
                self.notify(self.progress.get_nowait())
        except Empty:
            pass
        if self.render_job.done():
            job, self.render_job = self.render_job, None
            try:
                self.notify(job.result())
            except (OSError, ValueError, RuntimeError) as error:
                self.notify(str(error), error=True, dialog=True)

    def set_cursor(self, position, *, navigation="pointer"):
        position = max(0, min(position, self.timeline.duration))
        self.follow_playhead(position)
        if position == self.position and not self.played_to_end:
            return
        if position != self.position:
            self.preview_motion = navigation, 1 if position > self.position else -1
        self.position = position
        if self.playing:
            self.play_span(position)
        else:
            self.refresh_preview()

    def frame_target(self, path, target, clip_start=0, clip_end=None):
        index = self.frame_indexes.get(path)
        if index and index.frames:
            frames = index.frames
            frame = bisect_right(frames, target) - 1
            if frame < 0 or (target == clip_start and frames[frame] < clip_start
                             and frame + 1 < len(frames)
                             and (clip_end is None or frames[frame + 1] < clip_end)):
                frame = min(frame + 1, len(frames) - 1)
            target = frames[frame]
        return self.media[path], target, index

    def show_frame(self, target, *, predictions=None):
        media, position, index = target
        self.preview.show(media, position, index=index, predictions=predictions,
                          warm=self.preferences.mode is BrowseMode.KEYFRAMES,
                          backend=self.preferences.preview_backend)

    def timeline_frame(self, position):
        duration = self.timeline.duration
        target = min(position, max(0, duration - 1))
        hit = self.timeline.at(target)
        if hit is not None:
            _, clip, start = hit
            source_position = clip.start + target - start
            if clip.source not in self.frame_indexes and position == duration:
                source_position = max(clip.start, source_position - 50_000)
            return self.frame_target(clip.source, source_position, clip.start, clip.end)
        return None

    def predicted_frames(self):
        action, direction = self.preview_motion
        alternatives = tuple(other for other in ("arrow", "shift", "edge", "pointer") if other != action)
        seen = {self.position}
        # Continue the latest navigation in its current direction first.
        forward = self.position
        for _ in range(2):
            forward = self.navigation_position(forward, direction, action)
            if forward is None:
                break
            seen.add(forward)
            yield self.timeline_frame(forward)
        # Also cover a reversal and the other available navigation shortcuts.
        for candidate_direction, candidate_actions in ((-direction, (action,)),
                                                       (direction, alternatives),
                                                       (-direction, alternatives)):
            for candidate_action in candidate_actions:
                position = self.navigation_position(self.position, candidate_direction, candidate_action)
                if position is not None and position not in seen:
                    seen.add(position)
                    yield self.timeline_frame(position)
        for _ in range(self.preview.prediction_limit):
            if forward is None:
                break
            forward = self.navigation_position(forward, direction, action)
            if forward is not None and forward not in seen:
                seen.add(forward)
                yield self.timeline_frame(forward)

    def refresh_preview(self):
        self.playing = self.played_to_end = False
        duration = self.timeline.duration
        self.position = max(0, min(self.position, duration))
        target = self.timeline_frame(self.position)
        if target is not None:
            self.show_frame(target, predictions=(frame for frame in self.predicted_frames() if frame is not None))
        elif self.source is not None:
            self.show_frame(self.frame_target(self.source, 0))
        else:
            self.preview.stop(clear=True)
        span = self.playback_span(0 if self.position == duration else self.position)
        self.preview.plan_playback(span[0] if span is not None else None)

    def playback_span(self, position):
        hit = self.timeline.at(position)
        if hit is None:
            return None
        _, clip, start = hit
        end = start + clip.length
        request = PlaybackRequest.create(self.media[clip.source], clip.start + position - start,
                                         end - position, self.frame_indexes.get(clip.source),
                                         speed_steps=self.preferences.preview_speed_steps)
        return request, end

    def play_span(self, position):
        span = self.playback_span(position)
        if span is None:
            self.position = self.timeline.duration
            self.refresh_preview()
            self.played_to_end = True
            return
        request, self.play_end = span
        self.play_start = self.position = position
        self.follow_playhead(position)
        self.preview.play(request)
        following = self.playback_span(self.play_end)
        self.preview.plan_playback(following[0] if following is not None else None)

    def toggle_play(self):
        if self.playing:
            self.pause()
        elif self.timeline.clips:
            if self.played_to_end or self.position >= self.timeline.duration:
                self.position = 0
                self.played_to_end = False
            self.playing = True
            self.play_span(self.position)

    def pause(self):
        if self.playing:
            elapsed = self.preview.update()
            self.position = min(self.play_end, self.play_start + elapsed)
            self.follow_playhead(self.position)
            self.refresh_preview()

    def poll_initial_preview(self):
        path = self.initial_preview
        if path is None:
            return
        if (self.preview.still is None or self.preview.still[0] != path or path in self.index_errors
                or not any(clip.source == path for clip in self.timeline.clips)):
            self.initial_preview = None
        elif path in self.frame_indexes and not self.preview.loading:
            self.initial_preview = None
            if self.preview.failed:
                self.notify(f"Could not load the preview for {path.name}.", error=True)
            else:
                self.notify(f"Finished loading {path.name}.")

    def update(self):
        self.pan_at_scrub_edge()
        self.pan_at_trim_edge()
        self.poll_indexes()
        elapsed = self.preview.update()
        self.poll_initial_preview()
        if self.playing:
            if self.preview.failed:
                self.pause()
                self.notify("Could not decode the preview at this position.", error=True)
            else:
                position = self.play_start + elapsed
                if position != self.position:
                    self.follow_playhead(position)
                    self.position = position
                if self.position >= self.play_end:
                    self.play_span(self.play_end)
        self.poll_render()

    def write(self, value, x, y, *, font=None, color=TEXT, width=None, center=False):
        font = font or self.font
        if width is not None and font.size(value)[0] > width:
            while value and font.size(value + "…")[0] > width:
                value = value[:-1]
            value = value + "…" if value else ""
        image = font.render(value, True, color)
        rect = image.get_rect(center=(x, y)) if center else image.get_rect(topleft=(x, y))
        self.screen.blit(image, rect)

    def button(self, label, x, y, width, action, enabled=True, primary=False):
        rect = pygame.Rect(x, y, width, 30)
        self.buttons.append(Button(rect, label, action, enabled))
        hover = enabled and rect.collidepoint(pygame.mouse.get_pos())
        background = ("#90efdb" if hover else ACCENT) if enabled and primary else (
            "#2a394a" if hover else SURFACE)
        pygame.draw.rect(self.screen, background, rect, border_radius=6)
        pygame.draw.rect(self.screen, background if primary and enabled else BORDER, rect,
                         width=1, border_radius=6)
        color = "#112b2a" if primary and enabled else (TEXT if enabled else "#73849a")
        self.write(label, rect.centerx, rect.centery, color=color, center=True, font=self.small,
                   width=rect.width - 12)

    def panel(self, rect):
        pygame.draw.rect(self.screen, PANEL, rect, border_radius=10)
        pygame.draw.rect(self.screen, BORDER, rect, width=1, border_radius=10)

    def set_view(self, start, span=None):
        duration = max(1, self.timeline.duration)
        self.view_span = span if span is not None and span < duration else None
        self.visible_duration = self.view_span or duration
        self.view_start = max(0, min(start, duration - self.visible_duration))

    def follow_playhead(self, position):
        if position < self.view_start:
            self.set_view(position, self.view_span)
        elif position > self.view_start + self.visible_duration:
            self.set_view(position - self.visible_duration, self.view_span)

    def x_at(self, position):
        return self.track.x + round(self.track.width * (position - self.view_start) / self.visible_duration)

    def time_at(self, x):
        ratio = (x - self.track.x) / self.track.width
        return self.view_start + max(0.0, min(1.0, ratio)) * self.visible_duration

    def draw_bin(self, rect):
        self.panel(rect)
        self.write("Input files", rect.x + 15, rect.y + 14, font=self.heading)
        self.button("Import…", rect.right - 88, rect.y + 12, 72, self.import_files)
        self.bin_rows = pygame.Rect(rect.x + 12, rect.y + 54, rect.width - 24, rect.height - 111)
        row_count = max(1, self.bin_rows.height // 62)
        self.scroll = min(self.scroll, max(0, len(self.inputs) - row_count))
        self.rows = []
        if not self.inputs:
            self.write("No videos imported", self.bin_rows.x + 4, self.bin_rows.y + 5, color=MUTED)
        used_sources = {clip.source for clip in self.timeline.clips}
        status_width = self.small.size("Unused")[0]
        for index, path in enumerate(self.inputs[self.scroll:self.scroll + row_count]):
            info = self.media[path]
            row = pygame.Rect(self.bin_rows.x, self.bin_rows.y + index * 62, self.bin_rows.width, 58)
            self.rows.append((row, path))
            pygame.draw.rect(self.screen, SURFACE, row, border_radius=6)
            if path == self.source:
                color = ACCENT if self.input_focus else MUTED
                pygame.draw.rect(self.screen, color, row, width=1, border_radius=6)
            used = path in used_sources
            status = "Used" if used else "Unused"
            self.write(path.name, row.x + 10, row.y + 3, width=row.width - 28 - status_width)
            self.write(status, row.right - 10 - self.small.size(status)[0], row.y + 5,
                       color=ACCENT if used else MUTED, font=self.small)
            color = MUTED if self.can_add(path) else ERROR
            self.write(info.video_format, row.x + 10, row.y + 22, color=color, font=self.small,
                       width=row.width - 20)
            tracks = len(info.audio)
            detail = f"{timecode(info.duration, True)}   ·   {tracks} audio track{'s' if tracks != 1 else ''}"
            self.write(detail, row.x + 10, row.y + 39, color=MUTED, font=self.small,
                       width=row.width - 20)
        self.button("Add to timeline", rect.x + 12, rect.bottom - 43, rect.width - 120,
                    self.add, enabled=self.source is not None)
        self.button("Delete (Del)", rect.right - 100, rect.bottom - 43, 88,
                    self.delete_input, enabled=self.source is not None)

    def draw_preview(self, rect):
        self.panel(rect)
        self.write("Video preview", rect.x + 15, rect.y + 14, font=self.heading)
        steps = self.preferences.preview_speed_steps
        speed_y = rect.y + 10
        self.button("−", rect.right - 326, speed_y, 26,
                    lambda: self.set_preview_speed(steps - 1), enabled=steps > 1)
        self.button(f"{playback_speed_text(steps)}×", rect.right - 296, speed_y, 64, self.edit_preview_speed)
        self.button("+", rect.right - 228, speed_y, 26, lambda: self.set_preview_speed(steps + 1))
        backend = self.preferences.preview_backend
        self.button(f"Still preview: {backend.value}", rect.right - 194, rect.y + 10, 182,
                    self.toggle_preview_backend)
        video = pygame.Rect(rect.x + 12, rect.y + 48, rect.width - 24, rect.height - 98)
        pygame.draw.rect(self.screen, "#080b10", video, border_radius=6)
        if self.preview.frame is not None:
            width, height = self.preview.frame.get_size()
            scale = min(video.width / width, video.height / height)
            size = tuple(max(1, round(value * scale)) for value in (width, height))
            if getattr(self, "scaled_key", None) != (self.preview.frame, size):
                self.scaled_key = (self.preview.frame, size)
                self.scaled_frame = pygame.transform.smoothscale(self.preview.frame, size)
            self.screen.blit(self.scaled_frame, self.scaled_frame.get_rect(center=video.center))
        if self.preview.loading or self.preview.failed or self.preview.frame is None:
            label = "Loading frame…" if self.preview.loading else (
                "Preview unavailable" if self.preview.failed else "Import a video to preview it")
            size = self.font.size(label)
            plate = pygame.Rect(0, 0, size[0] + 22, 32)
            plate.center = video.center
            pygame.draw.rect(self.screen, BG, plate, border_radius=6)
            self.write(label, *video.center, color=MUTED, center=True)
        bottom = rect.bottom - 40
        self.button("Pause (Space)" if self.playing else "Play (Space)", rect.x + 12, bottom, 108,
                    self.toggle_play, enabled=bool(self.timeline.clips))
        stamp = f"{timecode(self.position, True)} / {timecode(self.timeline.duration, True)}"
        actual = self.preview.frame_backend
        if (not self.playing and self.preview.still is not None and actual
                and actual != backend.value and not self.preview.loading and not self.preview.failed):
            label = f"Using {actual}"
            width = self.small.size(label)[0]
            plate = pygame.Rect(video.x + 8, video.y + 8, width + 16, 26)
            pygame.draw.rect(self.screen, BG, plate, border_radius=6)
            self.write(label, plate.centerx, plate.centery, font=self.small, color=MUTED, center=True)
        width, height = self.preferences.preview_size
        self.button(f"{width}×{height}", rect.right - 108, bottom, 96, self.choose_preview_size)
        stamp_width = rect.width - 252
        stamp_font = self.mono if self.mono.size(stamp)[0] <= stamp_width else self.small
        self.write(stamp, rect.x + 136, bottom + 5, font=stamp_font, width=stamp_width)

    def draw_ruler(self, end):
        pixels_per_second = self.track.width * SECOND / self.visible_duration
        time_steps = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600, 86400)
        tick_step = next((step for step in time_steps if step * pixels_per_second >= 6),
                         ceil(6 / pixels_per_second / 86400) * 86400)
        label_width = self.small.size(timecode(int(end)))[0] + 12
        label_step = next((step for step in time_steps if step % tick_step == 0
                           and step * pixels_per_second >= label_width),
                          tick_step * ceil(label_width / (tick_step * pixels_per_second)))

        project = self.project_media
        for keyframes in (False, True):
            if not keyframes and (project is None or not project.frame_rate
                                  or pixels_per_second / project.frame_rate < 5):
                continue
            points = self.browse_points(keyframes)
            first = bisect_left(points, self.view_start)
            last = bisect_right(points, end)
            if last - first > self.track.width // 4:
                continue
            previous = self.track.left - 5
            for index in range(first, last):
                x = min(self.track.right - 1, self.x_at(points[index]))
                if x - previous >= 5:
                    color = "#58948d" if keyframes else "#546477"
                    height = 16 if keyframes else 4
                    pygame.draw.line(self.screen, color, (x, self.track.y - height), (x, self.track.y))
                    previous = x

        first_tick = ceil(self.view_start / (tick_step * SECOND)) * tick_step
        for tick in range(first_tick, int(end // SECOND) + 1, tick_step):
            x = self.x_at(tick * SECOND)
            tick_x = min(x, self.track.right - 1)
            labeled = tick % label_step == 0
            height = 12 if labeled or tick % 60 == 0 else 8
            color = MUTED if labeled else "#647488"
            pygame.draw.line(self.screen, color, (tick_x, self.track.y - height), (tick_x, self.track.y))
            if labeled and x + label_width - 8 < self.track.right:
                self.write(timecode(tick * SECOND), x + 2, self.ruler.y + 2, font=self.small, color=MUTED)

    def draw_timeline(self, rect):
        self.panel(rect)
        self.timeline_area = rect
        trim = self.trim_drag
        if trim is None:
            self.set_view(self.view_start, self.view_span)
        self.write("Timeline", rect.x + 15, rect.y + 12, font=self.heading)
        self.button("Category (Wheel)", rect.right - 313, rect.y + 9, 112,
                    lambda: self.change_category(1), enabled=self.selected is not None)
        self.category_rect = self.buttons[-1].rect
        self.button("Split (S)", rect.right - 193, rect.y + 9, 84, self.split,
                    enabled=bool(self.timeline.clips))
        self.button("Delete (Del)", rect.right - 101, rect.y + 9, 88, self.delete,
                    enabled=self.selected is not None)
        self.ruler = pygame.Rect(rect.x + 16, rect.y + 47, rect.width - 32, 30)
        self.track = pygame.Rect(self.ruler.x, self.ruler.bottom, self.ruler.width, 48)
        pygame.draw.rect(self.screen, BG, self.track, border_radius=4)
        view_end = self.view_start + self.visible_duration
        self.draw_ruler(view_end)
        colors = {path: CLIP_COLORS[index % len(CLIP_COLORS)]
                  for index, path in enumerate(self.media)}
        clips = self.timeline.clips
        if trim is not None:
            clips = clips[:trim.index] + (trim.draft,) + clips[trim.index + 1:]
        for index, clip, start in self.timeline.spans(clips):
            if start >= view_end:
                break
            x = max(self.track.left, self.x_at(start))
            end_x = min(self.track.right, self.x_at(start + clip.length))
            width = end_x - x
            if width <= 0:
                continue
            clip_rect = pygame.Rect(x, self.track.y, max(1, width - 1), self.track.height)
            pygame.draw.rect(self.screen, colors[clip.source], clip_rect, border_radius=4)
            if self.selected == index:
                color = MUTED if self.input_focus else ACCENT
                pygame.draw.rect(self.screen, color, clip_rect, width=2, border_radius=4)
            if width > 18:
                self.write(f"{clip.category} · {clip.source.name}", x + 11, clip_rect.y + 4, width=width - 22)
                self.write(timecode(clip.start, True), x + 11, clip_rect.y + 25, font=self.small,
                           color=MUTED, width=width - 22)
            if width > 10:
                if start >= self.view_start:
                    pygame.draw.line(self.screen, MUTED, (x + 4, clip_rect.y + 17),
                                     (x + 4, clip_rect.y + 31))
                if start + clip.length <= view_end:
                    pygame.draw.line(self.screen, MUTED, (end_x - 5, clip_rect.y + 17),
                                     (end_x - 5, clip_rect.y + 31))
        if not self.timeline.clips:
            self.write("Drop your first video here", self.track.centerx, self.track.centery,
                       color=MUTED, center=True)

        if self.view_start <= self.position <= view_end:
            head = min(self.track.right - 1, self.x_at(self.position))
            pygame.draw.line(self.screen, ACCENT, (head, self.ruler.y + 19),
                             (head, self.track.bottom + 2), 2)
            pygame.draw.polygon(self.screen, ACCENT, [(head - 4, self.ruler.y + 18),
                                                    (head + 4, self.ruler.y + 18),
                                                    (head, self.ruler.y + 24)])
        if self.drop_slot is not None:
            start = sum(clip.length for clip in self.timeline.clips[:self.drop_slot])
            x = max(self.track.left, min(self.track.right - 1, self.x_at(start)))
            kind, value, _ = self.drag
            color = ERROR if kind == "source" and not self.can_add(value) else TEXT
            pygame.draw.line(self.screen, color, (x, self.track.y - 4), (x, self.track.bottom + 3), 3)
        if trim is None:
            hint = ("Drag clip edges to trim   ·   Alt + wheel to zoom at playhead   ·   "
                    "Ctrl + wheel to pan   ·   Wheel over clips for A–Z")
        else:
            point = trim.draft.start if trim.left else trim.draft.end
            hint = f"{'Source in' if trim.left else 'Source out'}  {timecode(point, True)}"
        self.write(hint, rect.x + 16, rect.bottom - 25, color=MUTED, font=self.small, width=rect.width - 32)

    def draw_toolbar(self, width):
        mode = self.preferences.mode
        skips = self.preferences.active_skips
        arrow = skips["arrow"].label(mode)
        shift_arrow = skips["shift_arrow"].label(mode)
        controls = (
            (f"Arrow {arrow}", 90, self.set_arrow_skip, True),
            (f"Shift+Arrow {shift_arrow}", 120, lambda: self.set_arrow_skip(shift=True), True),
            ("Undo (Ctrl+Z)", 92, self.history, bool(self.timeline.past)),
            ("Redo (Ctrl+Y)", 92, lambda: self.history(redo=True), bool(self.timeline.future)),
            ("Open project (Ctrl+O)", 139, self.load, True),
            ("Save (Ctrl+S)", 87, self.save, True),
            ("Render", 60, self.start_render, bool(self.timeline.clips) and self.render_job is None),
        )
        gap = 8
        x = width - 11 - sum(control[1] for control in controls) - gap * (len(controls) - 1)
        if self.heading.size("VidEdit")[0] + 24 <= x:
            self.write("VidEdit", 16, 13, font=self.heading)
        if self.project is not None and x > 104:
            self.write(self.project.name, 96, 16, width=x - 104, color=MUTED)
        for label, button_width, action, enabled in controls:
            self.button(label, x, 11, button_width, action, enabled, primary=action == self.start_render)
            x += button_width + gap
        self.button(f"Browse: {mode.value}", 12, 48, 150, self.cycle_browse_mode)
        self.button("Snap to edges: On" if self.preferences.snap_edges else "Snap to edges: Off",
                    170, 48, 133, self.toggle_snap)
        self.button(f"Snap: {self.preferences.ruler_snap.value}", 311, 48, 135, self.cycle_ruler_snap)
        project = self.project_media
        label = f"Project · {project.video_format}" if project else "First clip sets the project format"
        self.write(label, 460, 53, color=MUTED, width=width - 476)

    def draw_status(self, width, y):
        progress = None
        job = self.index_job
        if job is not None and not job.cancelled.is_set() and not job.future.done():
            progress = f"{job.status} · {job.path.name}"
        elif self.initial_preview in self.frame_indexes and self.preview.loading:
            progress = f"Loading preview · {self.initial_preview.name}"
        action_width = width - 32
        if progress is not None:
            progress_width = width * 2 // 5
            action_width -= progress_width + 16
            self.write(progress, width - 16 - progress_width, y, font=self.small,
                       width=progress_width, color=ACCENT)
        self.write(self.status, 16, y, font=self.small, width=action_width,
                   color=ERROR if self.error else MUTED)

    def draw(self):
        self.screen = pygame.display.get_surface()
        width, height = self.screen.get_size()
        self.screen.fill(BG)
        self.buttons.clear()
        self.draw_toolbar(width)
        bin_width = min(315, max(235, width // 4))
        panel_height = height - 271
        self.draw_bin(pygame.Rect(12, 85, bin_width, panel_height))
        self.draw_preview(pygame.Rect(bin_width + 24, 85, width - bin_width - 36, panel_height))
        self.draw_timeline(pygame.Rect(12, height - 174, width - 24, 151))
        self.draw_status(width, height - 21)
        pygame.display.flip()

    def clip_at_pixel(self, x):
        for index, clip, start in self.timeline.spans():
            left, right = self.x_at(start), self.x_at(start + clip.length)
            if left <= x < right:
                return index, clip, left, right
        return None

    def mouse_down(self, pos):
        for button in self.buttons:
            if button.rect.collidepoint(pos):
                if button.enabled:
                    button.action()
                return
        for row, path in self.rows:
            if row.collidepoint(pos) and path in self.inputs:
                self.source = path
                self.input_focus = True
                self.drag = ("source", path, pos)
                if not self.timeline.clips:
                    self.refresh_preview()
                return
        if self.ruler.inflate(8, 0).collidepoint(pos):
            self.input_focus = False
            self.next_edge_pan = monotonic() + 0.15
            self.scrub_to(pos[0])
        elif self.track.collidepoint(pos):
            self.input_focus = False
            hit = self.clip_at_pixel(pos[0])
            self.selected = hit[0] if hit is not None else None
            if hit is None:
                return
            index, clip, left, right = hit
            handle = min(EDGE_PIXELS, (right - left) // 3)
            left_edge = left >= self.track.left and pos[0] - left < handle
            right_edge = right <= self.track.right and right - pos[0] <= handle
            if left_edge or right_edge:
                if self.preferences.pointer_mode is not BrowseMode.SECONDS and clip.source not in self.frame_indexes:
                    self.notify(self.index_errors.get(clip.source, "Indexing frames for this clip…"), error=True)
                    return
                self.pause()
                self.trim_drag = TrimDrag(index, left_edge, pos[0], clip, clip)
                self.trim_x = pos[0]
                self.next_edge_pan = monotonic() + 0.15
            else:
                self.drag = ("clip", index, pos)

    def clip_edges(self):
        return [start for _, _, start in self.timeline.spans()] + [self.timeline.duration]

    def scrub_to(self, x):
        self.scrub_x = x
        if not self.timeline.clips:
            return
        duration = self.timeline.duration
        target = self.time_at(x)
        if self.preferences.snap_edges:
            edge = nearest_point(self.clip_edges(), target)
            if (self.view_start <= edge <= self.view_start + self.visible_duration
                    and abs(x - self.x_at(edge)) <= EDGE_PIXELS):
                self.set_cursor(edge)
                return
        mode = self.preferences.pointer_mode
        if mode is BrowseMode.SECONDS:
            second = min(round(target / SECOND), duration // SECOND)
            self.set_cursor(second * SECOND)
            return
        hit = self.timeline.at(min(int(target), duration - 1))
        if hit is not None and hit[1].source not in self.frame_indexes:
            error = self.index_errors.get(hit[1].source)
            if error:
                self.notify(error, error=True)
            return
        points = self.browse_points(mode is BrowseMode.KEYFRAMES)
        position = nearest_point(points, target)
        if position is not None:
            self.set_cursor(position)

    def pan_at_scrub_edge(self):
        if self.scrub_x is None or self.view_span is None:
            return
        direction = (self.scrub_x >= self.track.right - 1) - (self.scrub_x <= self.track.left)
        now = monotonic()
        if direction and now >= self.next_edge_pan:
            self.next_edge_pan = now + 0.15
            step = max(1, self.visible_duration / 8)
            self.set_view(self.view_start + direction * step, self.view_span)
            self.scrub_to(self.scrub_x)

    def trim_to(self, x):
        self.trim_x = x
        trim = self.trim_drag
        clip = trim.original
        source = self.media[clip.source]
        mode = self.preferences.pointer_mode
        if mode is BrowseMode.SECONDS:
            points = range(0, source.duration, SECOND)
        else:
            index = self.frame_indexes[clip.source]
            points = index.keyframes if mode is BrowseMode.KEYFRAMES else index.frames
        delta = round((x - trim.x) * self.visible_duration / self.track.width) + trim.offset
        if trim.left:
            target = clip.start + delta
            limit = bisect_left(points, clip.end)
            frame = nearest_point(points, target, last=limit)
            choices = (clip.start, 0) if frame is None else (clip.start, frame, 0)
            cut = min(choices, key=lambda point: abs(point - target))
            draft = replace(clip, start=cut)
        else:
            target = clip.end + delta
            first = bisect_right(points, clip.start)
            frame = nearest_point(points, target, first=first)
            choices = (clip.end, source.duration) if frame is None else (clip.end, frame, source.duration)
            cut = min(choices, key=lambda point: abs(point - target))
            draft = replace(clip, end=cut)
        if draft != trim.draft:
            trim.draft = draft
            self.show_frame(self.frame_target(clip.source, cut if trim.left else cut - 1))

    def pan_at_trim_edge(self):
        trim = self.trim_drag
        x = self.trim_x
        if trim is None or x == trim.x:
            return
        direction = (x >= self.track.right - 1) - (x <= self.track.left)
        now = monotonic()
        if direction and now >= self.next_edge_pan:
            self.next_edge_pan = now + 0.15
            interval = {BrowseMode.SECONDS: SECOND, BrowseMode.KEYFRAMES: SECOND // 4,
                        BrowseMode.FRAMES: 1}[self.preferences.pointer_mode]
            step = max(interval, round(self.visible_duration / 10))
            duration = self.media[trim.original.source].duration
            trim.offset = max(-duration, min(duration, trim.offset + direction * step))
            self.trim_to(x)

    def mouse_move(self, pos):
        if self.trim_drag is not None:
            self.trim_to(pos[0])
            return
        if self.scrub_x is not None:
            self.scrub_to(pos[0])
        if self.drag is not None:
            _, _, origin = self.drag
            moved = max(abs(x - y) for x, y in zip(pos, origin)) >= 5
            if moved and self.track.inflate(16, 20).collidepoint(pos):
                self.drop_slot = self.timeline.insertion(self.time_at(pos[0]))
            else:
                self.drop_slot = None

    def mouse_up(self, pos):
        self.mouse_move(pos)
        if self.trim_drag is not None:
            trim, self.trim_drag = self.trim_drag, None
            self.trim_x = None
            if trim.draft != trim.original:
                self.timeline.trim(trim.index, trim.draft.start, trim.draft.end)
                self.notify("Clip trimmed. The following clips shifted together.")
            self.refresh_preview()
            return
        if self.drag is not None and self.drop_slot is not None:
            kind, value, _ = self.drag
            if kind == "source":
                self.add(value, self.drop_slot)
            else:
                self.selected = self.timeline.move(value, self.drop_slot)
                if self.selected != value:
                    self.refresh_preview()
                    self.notify("Clip moved.")
        self.drag = self.drop_slot = None
        self.scrub_x = None

    def wheel(self, pos, amount, mods):
        if not amount or self.trim_drag is not None:
            return
        if self.timeline_area.collidepoint(pos):
            if mods & pygame.KMOD_ALT:
                project = self.project_media
                rate = project.frame_rate if project is not None else None
                minimum = max(1, round(8 * SECOND / rate)) if rate else SECOND // 4
                span = max(minimum, self.visible_duration * 1.25 ** -amount)
                self.set_view(self.position - span / 2, span)
            elif mods & pygame.KMOD_CTRL:
                self.set_view(self.view_start - amount * self.visible_duration / 5, self.view_span)
            elif mods & pygame.KMOD_SHIFT:
                return
            elif self.category_rect.collidepoint(pos):
                self.change_category(-amount)
            elif self.track.collidepoint(pos):
                hit = self.clip_at_pixel(pos[0])
                if hit is not None:
                    self.change_category(-amount, hit[0])
        elif self.bin_rows.collidepoint(pos):
            self.scroll = max(0, self.scroll - amount)

    def step_position(self, position, direction, shift):
        mode = self.preferences.mode
        skip = self.preferences.active_skips["shift_arrow" if shift else "arrow"]
        if mode is BrowseMode.SECONDS:
            points = range(0, self.timeline.duration + 1, SECOND)
        else:
            points = self.browse_points(mode is BrowseMode.KEYFRAMES)
        if skip.time_based:
            first = bisect_right(points, position) if direction > 0 else 0
            last = len(points) if direction > 0 else bisect_left(points, position)
            return nearest_point(points, position + skip.amount * direction, first, last)
        return points.step(position, skip.amount * direction)

    def step_cursor(self, direction, shift):
        position = self.step_position(self.position, direction, shift)
        if position is not None:
            self.set_cursor(position, navigation="shift" if shift else "arrow")

    def edge_position(self, position, direction):
        edges = self.clip_edges()
        if direction > 0:
            index = bisect_right(edges, position)
        else:
            index = bisect_left(edges, position) - 1
        return edges[index] if 0 <= index < len(edges) else None

    def jump_to_clip_edge(self, direction):
        position = self.edge_position(self.position, direction)
        if position is not None:
            self.set_cursor(position, navigation="edge")

    def navigation_position(self, position, direction, action):
        if action == "edge":
            return self.edge_position(position, direction)
        if action != "pointer":
            return self.step_position(position, direction, action == "shift")
        mode = self.preferences.pointer_mode
        points = (range(0, self.timeline.duration + 1, SECOND) if mode is BrowseMode.SECONDS
                  else self.browse_points(mode is BrowseMode.KEYFRAMES))
        index = bisect_right(points, position) if direction > 0 else bisect_left(points, position) - 1
        return points[index] if 0 <= index < len(points) else None

    def key_down(self, key, mods):
        if self.trim_drag is not None:
            if key == pygame.K_ESCAPE:
                self.trim_drag = self.trim_x = None
                self.refresh_preview()
            return
        control = mods & pygame.KMOD_CTRL
        shift = mods & pygame.KMOD_SHIFT
        if key in (pygame.K_LEFT, pygame.K_RIGHT):
            direction = 1 if key == pygame.K_RIGHT else -1
            if control:
                self.jump_to_clip_edge(direction)
            else:
                self.step_cursor(direction, shift)
        elif control:
            if key == pygame.K_z:
                self.history(redo=bool(shift))
            elif key == pygame.K_y:
                self.history(redo=True)
            elif key == pygame.K_s:
                self.save()
            elif key == pygame.K_o:
                self.load()
        elif key == pygame.K_s:
            self.split()
        elif key in (pygame.K_DELETE, pygame.K_BACKSPACE):
            if self.input_focus:
                self.delete_input()
            else:
                self.delete()
        elif key == pygame.K_SPACE:
            self.toggle_play()

    def run(self):
        clock = pygame.time.Clock()
        self.draw()
        try:
            while self.running:
                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        self.running = False
                    elif event.type == pygame.VIDEORESIZE and (event.w < 760 or event.h < 530):
                        pygame.display.set_mode((max(760, event.w), max(530, event.h)), pygame.RESIZABLE)
                    elif event.type == pygame.KEYDOWN:
                        self.key_down(event.key, event.mod)
                    elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                        self.mouse_down(event.pos)
                    elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                        self.mouse_up(event.pos)
                    elif event.type == pygame.MOUSEMOTION:
                        self.mouse_move(event.pos)
                    elif event.type == pygame.MOUSEWHEEL:
                        self.wheel(pygame.mouse.get_pos(), event.y, pygame.key.get_mods())
                if self.running:
                    self.update()
                    self.draw()
                    clock.tick(60)
        finally:
            self.close()

    def close(self):
        self.preview.close()
        self.cancel_render.set()
        if self.index_job is not None:
            self.index_job.cancel()
        self.index_workers.shutdown(wait=True, cancel_futures=True)
        self.workers.shutdown(wait=True, cancel_futures=True)
        if self.popup is not None:
            self.popup.destroy()
        pygame.quit()


if __name__ == "__main__":
    Editor().run()
