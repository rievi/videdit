# VidEdit

VidEdit is a Python and Pygame video editor with one gapless timeline. FFmpeg handles preview decoding and stream-copy export.

## Run

Install Python with Tkinter and put `ffmpeg` and `ffprobe` on your `PATH`. This app was tested with Python 3.14, Pygame CE 2.5.8, and FFmpeg 9.

```powershell
python -m pip install -r requirements.txt
python editor.py
```

Click **Import**, then drag a video onto the timeline or click **Add to timeline**. The first clip sets the project's resolution and frame rate. Both are shown next to the toolbar and on each input file. Added clips must match both properties.

Click or drag on the ruler to move the playhead. The **Browse** control cycles through **Keyframes** (the default), **All frames**, and **Whole seconds**. VidEdit indexes frames in the background and caches recent previews, including nearby keyframes. The ruler shows unlabeled time ticks between labels and adds frame ticks as you zoom in. **Snap to edges** lets the mouse playhead land on nearby cut points, even between keyframes.

Use **Snap** beside **Snap to edges** to make the ruler jump to the nearest keyframe or whole second. The same setting snaps clip handles to source keyframes or whole seconds during trims and extensions. **None** follows the current Browse mode. Enabled edge snapping takes priority when scrubbing near a cut.

The bottom status line timestamps actions in local time and shows the file currently being indexed. Timeline sources take priority over files that are only in Input files.

Drag a clip by its body to reorder it. Drag either edge to trim it or restore available footage from its source. Following clips shift with the edit. Hold the pointer at either end of the timeline to continue trimming beyond the visible range, or press `Esc` to cancel a trim.

Preview playback uses the source's default audio track, or its first track when a default is unavailable.

Still previews use PyAV for direct decoding when available. VidEdit falls back to the FFmpeg command for inputs it cannot preview directly, including rotated video and MPEG transport streams.

Select a file under **Input files** and click **Delete (Del)** or press `Delete` to remove it and all its clips from the project. VidEdit releases its frame index from memory and the original file stays on disk.

While playing, seeking with the ruler or arrow keys resumes playback when the new preview is ready. The timeline follows the playhead when it moves outside the visible range. Hold a ruler drag at either edge to keep panning in that direction.

Click **Arrow** or **Shift+Arrow** next to **Undo** to set each skip. Each browse mode remembers both shortcuts separately and starts with skips of 1 and 5 seconds. In the frame-based modes, choose a frame count or a time in seconds, including fractions. Time skips land on the closest frame allowed by the mode in your direction of travel.

Scroll without Shift over a clip to choose its category A–Z. You can also select the clip and scroll over **Category (wheel)**, or click that button to advance one letter. Clips start at A, and both halves of a split inherit the original category.

| Action | Shortcut |
| --- | --- |
| Play or pause | `Space` |
| Move playhead by the Arrow skip length | `Left` or `Right` |
| Move playhead by the Shift+Arrow skip length | `Shift+Left` or `Shift+Right` |
| Jump to the previous or next clip boundary | `Ctrl+Left` or `Ctrl+Right` |
| Zoom around the playhead | `Alt+wheel` over the timeline |
| Pan horizontally | `Ctrl+wheel` over the timeline |
| Split at playhead | `S` |
| Remove the selected file or timeline clip in the active panel | `Delete` or `Backspace` |
| Undo or redo | `Ctrl+Z`, `Ctrl+Shift+Z` or `Ctrl+Y` |
| Save or open project | `Ctrl+S` or `Ctrl+O` |

Project files use `.vedit` and reference the original media. Keep the original videos available when reopening a project.

A project save includes frame indexes that have finished building. VidEdit reuses these indexes on open when the source files still match. It rebuilds missing or outdated indexes in the background.

Saving a project stores the active browse mode, snapping settings, and both shortcut settings for all three modes. Settings changed before you save or open a project become the defaults for future sessions.

Undo tracks input imports and removals as well as clip edits. Undoing a file removal restores the file and its clips and queues the file for indexing. History has no fixed action limit and resets when you open a project. A new edit clears the redo history.

When clips are removed, the playhead follows the same surviving frame. If its clip is removed, it moves to the cut where that clip was.

## Render

Click **Render** and choose MKV or MP4. The exporter copies the video bitstream and every audio track, including multichannel audio. MP4 requires codec support for every track in the installed FFmpeg. Choose MKV when a track cannot be copied to MP4. Joining files requires matching video settings and matching audio track layouts, codecs, and order.

Stream-copy export starts at the usable video keyframe at or before each in-point and extends to the keyframe at or after the out-point, or to the end of the source. Adjacent selections can repeat footage around a cut between keyframes. A chapter starts at each rendered clip boundary. Its title uses the category, original filename, and actual copied source start time in whole seconds, such as `C recording.mkv 00:02:15`.

Rendering seeks to the selected ranges. It writes temporary segments beside the destination and then joins them into the exported MKV. Allow disk space for the segments and the output.
