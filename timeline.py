"""The single-track edit model and portable project file format."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from string import ascii_uppercase
from tempfile import NamedTemporaryFile

from frame_index import FrameIndex


SECOND = 1_000_000
CATEGORIES = tuple(ascii_uppercase)


def timecode(microseconds, decimals=False):
    seconds, fraction = divmod(microseconds, SECOND)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    base = f"{hours:02}:{minutes:02}:{seconds:02}"
    return f"{base}.{fraction // 1000:03}" if decimals else base


def nearest_point(points, position, first=0, last=None):
    last = len(points) if last is None else last
    if first >= last:
        return None
    index = bisect_left(points, position, first, last)
    if index == last or (index > first and position - points[index - 1] <= points[index] - position):
        index -= 1
    return points[index]


@dataclass(frozen=True)
class Clip:
    source: Path
    start: int
    end: int
    category: str = CATEGORIES[0]

    @property
    def length(self):
        return self.end - self.start


class Timeline:
    def __init__(self, clips=(), *, inputs=(), media=None):
        self.clips = tuple(clips)
        self.inputs = tuple(inputs)
        self.media = {} if media is None else dict(media)
        self.past = []
        self.future = []

    def spans(self, clips=None):
        position = 0
        for index, clip in enumerate(self.clips if clips is None else clips):
            yield index, clip, position
            position += clip.length

    @property
    def duration(self):
        return sum(clip.length for clip in self.clips)

    def at(self, position):
        for index, clip, start in self.spans():
            if start <= position < start + clip.length:
                return index, clip, start
        return None

    def insertion(self, position):
        for index, clip, start in self.spans():
            if position < start + clip.length / 2:
                return index
        return len(self.clips)

    def removed_spans(self, before, after):
        # Deletes and inserts keep the surviving clip objects in their original order.
        survivors = iter(after)
        survivor = next(survivors, None)
        removed = []
        for _, clip, start in self.spans(before):
            if clip is survivor:
                survivor = next(survivors, None)
            else:
                removed.append((start, clip.length))
        return removed if survivor is None else ()

    def playhead_after_ripple(self, position, previous_clips):
        if len(previous_clips) > len(self.clips):
            removed = self.removed_spans(previous_clips, self.clips)
            return position - sum(max(0, min(length, position - start)) for start, length in removed)
        if previous_clips and len(previous_clips) < len(self.clips):
            for start, length in self.removed_spans(self.clips, previous_clips):
                if position < start:
                    break
                position += length
        return position

    def commit(self, clips=None, *, inputs=None, media=None):
        previous = self.clips, self.inputs, self.media
        updated = (self.clips if clips is None else tuple(clips),
                   self.inputs if inputs is None else tuple(inputs),
                   self.media if media is None else dict(media))
        if updated != previous:
            self.past.append(previous)
            self.clips, self.inputs, self.media = updated
            self.future.clear()

    def add(self, clip, slot):
        self.commit(self.clips[:slot] + (clip,) + self.clips[slot:])
        return slot

    def move(self, index, slot):
        clips = list(self.clips)
        clip = clips.pop(index)
        slot -= slot > index
        clips.insert(slot, clip)
        self.commit(clips)
        return slot

    def delete(self, index):
        self.commit(self.clips[:index] + self.clips[index + 1:])

    def categorize(self, index, category):
        clip = replace(self.clips[index], category=category)
        self.commit(self.clips[:index] + (clip,) + self.clips[index + 1:])

    def trim(self, index, start, end):
        if not 0 <= start < end:
            raise ValueError("A clip must have a positive length.")
        clip = replace(self.clips[index], start=start, end=end)
        self.commit(self.clips[:index] + (clip,) + self.clips[index + 1:])

    def split(self, position):
        hit = self.at(position)
        if hit is None:
            return None
        index, clip, start = hit
        if position == start:
            return None
        cut = clip.start + position - start
        self.commit(self.clips[:index] + (replace(clip, end=cut), replace(clip, start=cut))
                    + self.clips[index + 1:])
        return index + 1

    def undo(self):
        if self.past:
            self.future.append((self.clips, self.inputs, self.media))
            self.clips, self.inputs, self.media = self.past.pop()

    def redo(self):
        if self.future:
            self.past.append((self.clips, self.inputs, self.media))
            self.clips, self.inputs, self.media = self.future.pop()


class BrowsePoints:
    """A searchable view of source frames from the portions used by the timeline."""

    def __init__(self, timeline, indexes, keyframes):
        self.offsets = []
        self.ranges = []
        self.length = 0
        for _, clip, start in timeline.spans():
            index = indexes.get(clip.source)
            if index is None:
                continue
            points = index.keyframes if keyframes else index.frames
            first = bisect_left(points, clip.start)
            end = bisect_left(points, clip.end, first)
            if first < end:
                self.offsets.append(self.length)
                self.ranges.append((points, first, start - clip.start))
                self.length += end - first

    def __len__(self):
        return self.length

    def __getitem__(self, index):
        if not 0 <= index < self.length:
            raise IndexError(index)
        group = bisect_right(self.offsets, index) - 1
        points, first, shift = self.ranges[group]
        return points[first + index - self.offsets[group]] + shift

    def step(self, position, count):
        if not self:
            return None
        if count > 0:
            first = bisect_right(self, position)
            return self[min(first + count - 1, len(self) - 1)] if first < len(self) else None
        last = bisect_left(self, position)
        return self[max(0, last + count)] if last > 0 else None


def save_project(path, sources, clips, cursor, preferences=None, *, frame_indexes=None):
    def reference(source):
        try:
            return os.path.relpath(source, path.parent)
        except ValueError:
            return str(source)

    sources, clips = tuple(sources), tuple(clips)
    data = {
        "version": 2,
        "sources": [reference(source) for source in sources],
        "clips": [{"source": reference(clip.source), "start_us": clip.start, "end_us": clip.end,
                   "category": clip.category} for clip in clips],
        "cursor_us": cursor,
    }
    if preferences is not None:
        data["preferences"] = preferences.to_data()
    if frame_indexes:
        active = set(sources) | {clip.source for clip in clips}
        saved_indexes = {}
        for source, index in frame_indexes.items():
            if source in active:
                value = index.to_data(source)
                if value is not None:
                    saved_indexes[reference(source)] = value
        if saved_indexes:
            data["frame_indexes"] = saved_indexes
    write_json(path, data)


def write_json(path, data):
    pending = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                delete=False) as stream:
            pending = Path(stream.name)
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def load_project(path, probe, *, preferences=None, frame_indexes=None):
    def reference(value):
        if not isinstance(value, str) or not value:
            raise ValueError("Invalid media path in project.")
        return (path.parent / value).resolve()

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") not in (1, 2):
        raise ValueError("Unsupported project format.")
    if not isinstance(data.get("sources"), list) or not isinstance(data.get("clips"), list):
        raise ValueError("Invalid source list or timeline.")
    sources = dict.fromkeys(reference(value) for value in data["sources"])
    inputs = list(sources)
    clips = []
    for item in data["clips"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid clip in project.")
        source = reference(item.get("source"))
        start, end = item.get("start_us"), item.get("end_us")
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            raise ValueError(f"Invalid clip range for {source.name}.")
        category = item.get("category", CATEGORIES[0])
        if category not in CATEGORIES:
            raise ValueError(f"Invalid clip category for {source.name}.")
        sources[source] = None
        clips.append(Clip(source, start, end, category))

    sources = {source: probe(source) for source in sources}
    for clip in clips:
        if clip.end > sources[clip.source].duration:
            raise ValueError(f"A saved clip extends past the end of {clip.source.name}.")
    legacy = data["version"] == 1
    cursor = data.get("cursor_seconds" if legacy else "cursor_us", 0)
    if type(cursor) is not int:
        raise ValueError("Invalid playhead position.")
    if preferences is not None:
        preferences.apply(data.get("preferences"))
    if frame_indexes is not None:
        saved_indexes = data.get("frame_indexes")
        if isinstance(saved_indexes, dict):
            for name, value in saved_indexes.items():
                try:
                    source = sources.get(reference(name))
                except (OSError, ValueError, RuntimeError):
                    continue
                if source is not None:
                    index = FrameIndex.from_data(value, source)
                    if index is not None:
                        frame_indexes[source.path] = index
    timeline = Timeline(clips, inputs=inputs, media=sources)
    return sources, timeline, cursor * SECOND if legacy else cursor, inputs
