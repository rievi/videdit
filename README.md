# VidEdit

VidEdit is a Python and Pygame video editor with one gapless timeline. FFmpeg handles preview decoding and stream-copy export.

## Run

For the packaged Windows build, keep `VidEdit.exe` wherever you want to run it and make sure `ffmpeg` and `ffprobe` are available on your `PATH`. The `build` folder is used when packaging the app. The executable includes the Python runtime and both still-preview decoders.

### Run from source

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

When the playhead settles while paused, VidEdit prepares the video and audio buffers for playback. During playback it prepares the next clip shortly before the cut. Pausing preserves the current playback streams, and seeks within their retained samples can reuse them in either direction.

Use **−** and **+** beside the preview speed to change it by 0.05×, or click the multiplier to enter a value directly. The minimum is 0.05× and there is no maximum setting. The multiplier is saved with the project and applies to preview playback.

Use **Still preview** in the preview panel to switch between **PyAV** and **Media Foundation**. The app shows which decoder is used when a frame falls back. Media Foundation uses Windows' software decoder for compatible sources. Video with reordered frames uses the existing PyAV or FFmpeg path. The choice is saved with the other browsing preferences.

Both still-preview decoders keep their readers open across requests and reuse decoding within a group of pictures during forward browsing. Click the resolution button beside the preview time display to choose a preview resolution from 320×180 through 1920×1080 (768×432 by default). This setting applies to still previews and playback and is saved in the project and browsing defaults.

Predictive caching prepares upcoming still previews in the background based on your latest navigation direction, browse mode, arrow skips, and clip boundaries. It also anticipates nearby scrubbing positions and reversals. Both still-preview decoders use the cache, which limits the number of stored frames according to the preview resolution.

To bundle Media Foundation in a source build, compile its helper from a Visual Studio Developer PowerShell with the Windows SDK installed, then build with `VidEdit.spec`.

```powershell
New-Item -ItemType Directory -Path build -Force | Out-Null
cl /nologo /O2 /MT /EHsc /Fobuild/mf-preview.obj /Febuild/mf-preview.exe native/mf_preview.cpp /link mfplat.lib mfreadwrite.lib mfuuid.lib ole32.lib propsys.lib
```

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
