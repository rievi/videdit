"""FFmpeg probing and keyframe-aligned stream-copy export."""

import csv
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import cached_property
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Thread

from frame_index import FrameIndex, source_signature
from timeline import SECOND, timecode


PROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FFMPEG = ("ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin")
FFPROBE = ("ffprobe", "-v", "error", "-of", "json")
RENDER_FORMATS = {".mkv": "Matroska video", ".mp4": "MP4 video"}


def seconds(microseconds):
    return f"{Decimal(microseconds) / SECOND:.6f}"


def micros(value):
    try:
        return round(Decimal(value) * SECOND)
    except (TypeError, ValueError, InvalidOperation):
        return None


def execute(args, *, cwd=None, cancelled=None):
    try:
        with subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=PROCESS_FLAGS) as process:
            while True:
                if cancelled is not None and cancelled.is_set():
                    process.kill()
                    raise RuntimeError("Render cancelled.")
                try:
                    stdout, stderr = process.communicate(timeout=0.2 if cancelled else None)
                    break
                except subprocess.TimeoutExpired:
                    continue
    except FileNotFoundError as error:
        raise RuntimeError(f"Install FFmpeg and put {args[0]} on PATH.") from error
    if process.returncode:
        raise RuntimeError(stderr.decode("utf-8", errors="replace").strip() or
                           f"{args[0]} exited with code {process.returncode}.")
    return stdout


VIDEO_SETTINGS = ("codec_name", "profile", "pix_fmt", "sample_aspect_ratio",
                  "field_order", "color_range", "color_space", "color_transfer", "color_primaries",
                  "extradata_hash")
AUDIO_SETTINGS = ("codec_name", "profile", "sample_rate", "channels", "channel_layout",
                  "extradata_hash")


@dataclass(frozen=True)
class Media:
    path: Path
    duration: int
    video: dict
    audio: tuple
    origin: int = 0

    @property
    def resolution(self):
        return self.video["width"], self.video["height"]

    @cached_property
    def frame_rate(self):
        for key in ("avg_frame_rate", "r_frame_rate"):
            try:
                rate = Fraction(self.video.get(key, "0"))
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            if rate > 0:
                return rate
        return None

    @cached_property
    def video_format(self):
        width, height = self.resolution
        rate = f"{float(self.frame_rate):.3f}".rstrip("0").rstrip(".") if self.frame_rate else None
        return f"{width}×{height} · {rate + ' fps' if rate else 'Unknown fps'}"

    @property
    def maps(self):
        return [argument for stream in (self.video, *self.audio)
                for argument in ("-map", f"0:{stream['index']}")]

    @property
    def audio_preview(self):
        if self.audio:
            return next((track for track in self.audio if track.get("disposition", {}).get("default")),
                        self.audio[0])["index"]
        return None


def probe(path):
    if not path.is_file():
        raise ValueError(f"Media file is missing: {path}")
    data = json.loads(execute([*FFPROBE, "-show_format", "-show_streams", "-show_data_hash",
                               "sha256", str(path)]))
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream["codec_type"] == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError(f"{path.name} has no video stream.")
    audio = tuple(stream for stream in streams if stream["codec_type"] == "audio")
    container = data.get("format", {})
    origin = micros(container.get("start_time")) or 0
    video_start = micros(video.get("start_time"))
    duration = micros(video.get("duration"))
    if duration is not None:
        duration += (video_start if video_start is not None else origin) - origin
    else:
        tag = next((v for k, v in video.get("tags", {}).items() if k.lower() == "duration"), "")
        clock = tag.split(":")
        if len(clock) == 3 and all(part.isdigit() for part in clock[:2]):
            fraction = micros(clock[2])
            if fraction is not None:
                duration = (int(clock[0]) * 3600 + int(clock[1]) * 60) * SECOND + fraction - origin
    duration = duration or micros(container.get("duration"))
    if duration is None or duration <= 0:
        raise ValueError(f"Could not determine video duration for {path.name}.")
    return Media(path, duration, video, audio, origin)


def check_compatible(sources):
    first, *others = sources
    for source in others:
        width, height = source.resolution
        expected_width, expected_height = first.resolution
        if (width, height) != (expected_width, expected_height):
            raise ValueError(f"{source.path.name} is {width}×{height} and {first.path.name} is "
                             f"{expected_width}×{expected_height}. Stream-copy export requires "
                             "matching resolutions.")
        if len(source.audio) != len(first.audio):
            raise ValueError(f"{source.path.name} has {len(source.audio)} audio tracks and "
                             f"{first.path.name} has {len(first.audio)}. Copying requires matching tracks.")
        for key in VIDEO_SETTINGS:
            if source.video.get(key) != first.video.get(key):
                raise ValueError(f"{source.path.name} and {first.path.name} have different video "
                                 f"settings ({key}). Stream-copy export requires matching inputs.")
        if source.video.get("side_data_list") != first.video.get("side_data_list"):
            raise ValueError(f"{source.path.name} and {first.path.name} have different video metadata.")
        for index, (left, right) in enumerate(zip(source.audio, first.audio), 1):
            for key in AUDIO_SETTINGS:
                if left.get(key) != right.get(key):
                    raise ValueError(f"Audio track {index} in {source.path.name} differs from "
                                     f"{first.path.name} ({key}). Copying requires matching tracks.")
            languages = [track.get("tags", {}).get("language", "und") for track in (left, right)]
            if "und" not in languages and languages[0] != languages[1]:
                raise ValueError(f"Audio track {index} has a different language in {source.path.name}.")


def index_frames(source, cancelled, report=None):
    signature = source_signature(source)
    # These codecs expose one presentation timestamp per picture in the demuxed packets.
    packet_codecs = {"h264", "hevc", "mpeg2video", "mpeg4", "mjpeg", "prores", "ffv1", "rawvideo"}
    index = None
    if source.video.get("codec_name") in packet_codecs:
        index = read_frame_index(source, cancelled, report, packets=True)
    if index is None or not index.keyframes:
        index = read_frame_index(source, cancelled, report, packets=False)
    if index is None or not index.frames:
        raise ValueError(f"Could not find frame timestamps in {source.path.name}.")
    if signature != source_signature(source):
        raise ValueError(f"{source.path.name} changed during indexing.")
    return replace(index, signature=signature)


def read_frame_index(source, cancelled, report, *, packets):
    if cancelled.is_set():
        raise RuntimeError("Frame indexing cancelled.")
    stream = str(source.video["index"])
    timestamp_key = "pts_time" if packets else "best_effort_timestamp_time"
    entries = f"packet={timestamp_key},flags" if packets else f"frame={timestamp_key},key_frame"
    scan = "-show_packets" if packets else "-show_frames"
    stage = "Indexing frames" if packets else "Decoding frames"
    args = ["ffprobe", "-v", "error", "-select_streams", stream, "-of", "compact=p=0",
            scan, "-show_entries", entries, str(source.path)]
    try:
        # Keep stderr separate so ffprobe can emit errors without blocking the stdout reader.
        with TemporaryFile() as errors, subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
                text=True, encoding="utf-8", errors="replace", creationflags=PROCESS_FLAGS) as process:
            finished = Event()

            def stop_on_cancel():
                while not finished.wait(0.1):
                    if cancelled.is_set():
                        if process.poll() is None:
                            process.kill()
                        return

            watcher = Thread(target=stop_on_cancel)
            watcher.start()
            try:
                index = parse_frame_index(process.stdout, source, timestamp_key, packets, report, stage)
                if index is not None:
                    process.wait()
                if cancelled.is_set():
                    raise RuntimeError("Frame indexing cancelled.")
                if index is not None and process.returncode:
                    errors.seek(0)
                    detail = errors.read().decode("utf-8", errors="replace").strip()
                    raise RuntimeError(detail or f"ffprobe exited with code {process.returncode}.")
                return index
            finally:
                if process.poll() is None:
                    process.kill()
                finished.set()
                watcher.join()
    except FileNotFoundError as error:
        raise RuntimeError("Install FFmpeg and put ffprobe on PATH.") from error


def parse_frame_index(lines, source, timestamp_key, packets, report, stage):
    frames = set()
    keyframes = set()
    progress = 0
    if report is not None:
        report(f"{stage} {progress}%")
    for line in lines:
        fields = dict(field.split("=", 1) for field in line.split("|") if "=" in field)
        flags = fields.get("flags", "")
        if "D" in flags or timestamp_key not in fields:
            continue
        timestamp = micros(fields[timestamp_key])
        if timestamp is None:
            if packets:
                return None
            continue
        position = timestamp - source.origin
        if 0 <= position < source.duration:
            frames.add(position)
            if "K" in flags or fields.get("key_frame") == "1":
                keyframes.add(position)
        if report is not None:
            percent = min(99, max(0, position * 100 // source.duration))
            if percent > progress:
                progress = percent
                report(f"{stage} {progress}%")
    return FrameIndex(tuple(sorted(frames)), tuple(sorted(keyframes)))


def keyframe_times(path, stream, interval, cancelled):
    result = json.loads(execute([*FFPROBE, "-select_streams", str(stream), "-read_intervals", interval,
                                 "-show_entries", "packet=pts_time,flags", str(path)],
                                cancelled=cancelled))
    return [timestamp for packet in result.get("packets", []) if "K" in packet.get("flags", "")
            if (timestamp := micros(packet.get("pts_time"))) is not None]


def preceding_keyframe(source, position, cancelled):
    index = source.video["index"]
    target = position + source.origin
    seek = seconds(target) if position else ""
    opening = keyframe_times(source.path, index, f"{seek}%+#1", cancelled)
    if opening and (opening[0] <= target or position == 0):
        return opening[0] - source.origin

    # If a demuxer lands on a later packet, look back until the requested keyframe is visible.
    lookback = SECOND
    while position > 0:
        start = max(0, position - lookback)
        seek = seconds(start + source.origin) if start else ""
        interval = f"{seek}%{seconds(target + 1)}"
        candidates = keyframe_times(source.path, index, interval, cancelled)
        preceding = [key for key in candidates if key <= target]
        if preceding:
            return max(preceding) - source.origin
        if start == 0:
            return preceding_keyframe(source, 0, cancelled)
        lookback *= 2
    raise ValueError(f"{source.path.name} has no usable opening keyframe.")


def following_keyframe(source, position, cancelled):
    index = source.video["index"]
    target = position + source.origin
    lookahead = SECOND * 2
    while position < source.duration:
        stop = position + lookahead
        end = seconds(stop + source.origin) if stop < source.duration else ""
        interval = f"{seconds(target)}%{end}"
        candidates = keyframe_times(source.path, index, interval, cancelled)
        following = [key for key in candidates if key >= target]
        if following:
            return min(following) - source.origin
        if not end:
            break
        lookahead *= 2
    return None


def copy_clip(source, clip, folder, index, cancelled):
    start = preceding_keyframe(source, clip.start, cancelled)
    if start >= clip.end:
        raise ValueError(f"{source.path.name} has no usable video before {timecode(clip.end, True)}.")
    end = following_keyframe(source, clip.end, cancelled)
    prefix = f"clip-{index}"
    list_name = prefix + ".csv"
    seek = []
    packet_filters = []
    if start > 0:
        seek = ["-ss", seconds(start)]
        # A demuxer can seek to an earlier GOP for reordered frames. Drop only that pre-roll.
        # The original PTS and file origin may each have been rounded to microseconds.
        cutoff = seconds(start - 2)
        packet_filters = ["-bsf:v", f"noise=amount=0:drop='lt(pts*tb,{cutoff})'"]
        if source.audio:
            packet_filters += ["-bsf:a", f"noise=amount=0:drop='lte((pts+duration)*tb,{cutoff})'"]
    # Read a little past the closing keyframe so the segment muxer can finish the chosen GOP.
    limit = ["-to", seconds(end + 1000)] if end is not None else []
    split = (end if end is not None else source.duration + SECOND) - start
    execute([*FFMPEG, "-copyts", "-start_at_zero", *seek, "-i", str(source.path), *limit,
             *source.maps, "-map_chapters", "-1", "-c", "copy", *packet_filters,
             "-avoid_negative_ts", "disabled",
             "-f", "segment", "-segment_format", "matroska",
             "-segment_format_options", "avoid_negative_ts=disabled", "-reference_stream", "v:0",
             "-segment_times", seconds(split), "-segment_time_delta", "0.001",
             "-segment_list", list_name, prefix + "-%d.mkv"],
            cwd=folder, cancelled=cancelled)
    with (folder / list_name).open(newline="", encoding="utf-8") as stream:
        pieces = list(csv.reader(stream))
    if not pieces or (end is not None and len(pieces) < 2):
        raise ValueError(f"Could not copy the cut at {timecode(clip.end, True)} in {source.path.name}.")
    name, _, last_frame_end = pieces[0]
    first = keyframe_times(folder / name, "v:0", "%+#1", cancelled)
    # The temporary Matroska file stores timestamps at millisecond precision.
    if not first or abs(first[0] - start) > 500:
        raise ValueError(f"Could not seek to the keyframe at {timecode(start, True)} in {source.path.name}.")
    if end is not None:
        end = micros(pieces[1][1])
    else:
        end = micros(last_frame_end)
    if end is None or end <= first[0]:
        raise ValueError(f"Could not determine a clip length in {source.path.name}.")
    return name, first[0], start, end


def escape_metadata(value):
    for char in "\\=;#\n":
        value = value.replace(char, "\\" + char)
    return value


def check_mp4(source, folder, cancelled):
    # A zero-duration copy checks the installed muxer's stream support without copying footage.
    try:
        execute([*FFMPEG, "-i", str(source.path), "-t", "0", *source.maps, "-map_chapters", "-1",
                 "-c", "copy", "format-check.mp4"], cwd=folder, cancelled=cancelled)
    except RuntimeError as error:
        if "not currently supported in container" in str(error) or "support is experimental" in str(error):
            raise ValueError(f"MP4 cannot copy every stream from {source.path.name}. "
                             f"Choose MKV to keep all streams.\n\n{error}") from error
        raise


def render(clips, media, destination, report, cancelled):
    if not clips:
        raise ValueError("Add clips to the timeline before rendering.")
    if destination.resolve() in media:
        raise ValueError("Choose an output path different from your source files.")
    extension = destination.suffix.lower()
    if extension not in RENDER_FORMATS:
        raise ValueError("Use an .mkv or .mp4 output filename.")

    sources = [media[path] for path in dict.fromkeys(clip.source for clip in clips)]
    check_compatible(sources)

    with TemporaryDirectory(prefix="videdit-", dir=destination.parent) as temp:
        folder = Path(temp)
        if extension == ".mp4":
            report("Checking MP4 stream compatibility…")
            check_mp4(sources[0], folder, cancelled)
        script = ["ffconcat version 1.0"]
        metadata = [";FFMETADATA1"]
        cursor = 0
        shifted = 0
        copied = {}
        for index, clip in enumerate(clips):
            report(f"Copying clip {index + 1}/{len(clips)}  •  {clip.source.name}")
            source = media[clip.source]
            selection = (clip.source, clip.start, clip.end)
            if selection not in copied:
                copied[selection] = copy_clip(source, clip, folder, index, cancelled)
            name, inpoint, start_source, end_source = copied[selection]
            chapter_start = cursor
            length = end_source - inpoint
            script.extend([f"file {name}", f"inpoint {seconds(inpoint)}", f"duration {seconds(length)}"])
            cursor += length
            shifted += start_source != clip.start or (clip.end < source.duration and end_source != clip.end)
            title = escape_metadata(f"{clip.category} {clip.source.name} {timecode(start_source)}")
            metadata.extend(["[CHAPTER]", "TIMEBASE=1/1000000", f"START={chapter_start}",
                             f"END={cursor}", f"title={title}"])

        (folder / "clips.ffconcat").write_text("\n".join(script) + "\n", encoding="ascii")
        (folder / "chapters.ffmeta").write_text("\n".join(metadata) + "\n", encoding="utf-8")
        report(f"Writing {extension[1:].upper()}  •  copying video and every audio track")
        audio_options = []
        if sources[0].audio and len(script) > 4:
            # Copied audio packets can straddle a video keyframe. Keep them in order at a seam.
            audio_options = ["-bsf:a", "setts=ts='if(eq(N,0),TS,max(TS,PREV_OUTDTS+1))'"]
        output = f"output{extension}"
        execute([*FFMPEG, "-copyts", "-f", "concat", "-i", "clips.ffconcat", "-f", "ffmetadata", "-i",
                 "chapters.ffmeta", "-map", "0:v:0", "-map", "0:a?", "-map_chapters", "1",
                 "-c", "copy", *audio_options, "-avoid_negative_ts", "disabled", output],
                cwd=folder, cancelled=cancelled)
        if cancelled.is_set():
            raise RuntimeError("Render cancelled.")
        (folder / output).replace(destination)

    note = f"  •  {shifted} clip{'s' if shifted != 1 else ''} adjusted to keyframes" if shifted else ""
    return f"Exported {destination.name}{note}"
