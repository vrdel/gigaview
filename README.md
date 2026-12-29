# Gigaview

Gigaview is a tiled image workspace for large images and image collections, built around:

- `Pillow` for image decoding, metadata, and label rasterization
- a bundled Rust/C tool for cache preparation
- `PyOpenGL` for OpenGL 3.3 core rendering with GLSL shaders and a reusable vertex buffer
- `PySDL2` for windowing and input
- `sqlite3` for persistent file and tile caches

The application separates SDL windowing and input, scene management, shader-based
rendering, and asynchronous tile loading. The arrows below show ownership or use;
the database and worker components are shared within a viewer session.

```text
GigaviewApp
  -> view()
     -> SDLViewer (window and input)
        -> Viewer (scene and rendering)
           -> ViewerState
           -> RectangleRenderer
           -> TextureCache -> TileTextureArrays
           -> RenderProfiler (optional)
           -> Workspace -> Image
              -> ImageTileCache
                 -> TileProvider (protocol; implemented by DatabaseTileProvider)
                    -> DatabaseThread
           -> DatabaseThread (cache discovery and refresh)
     -> DatabaseThread
        -> Database (SQLite cache)
        -> JobManager (background workers)
           -> tiling.py (Pillow)
              -> probe_file_entry()
     -> native preparation (preview cache initialization)
     -> PeriodicPreparer (optional preview refresh)
        -> native preparation
  -> prepare()
     -> native preparation

native preparation
  -> bundled gigaview/bin/gigaview-prepare (Rust/C subprocess)
     -> SQLite cache (same format as Database)
```

Implementation details:

- the viewer loads prepared tiles asynchronously. By default, missing tiles
  fall back to available cached imagery or a placeholder. Pass
  `--generate-missing-tiles` to build missing levels on demand, run `prepare`
  to fill the cache ahead of time, or use `view --preview` for a temporary cache.
- `prepare` and preview cache initialization use the bundled Rust/C preparation tool;
  `PeriodicPreparer` can rerun it at a configured interval while a preview is open
- viewer interaction state is split into `Viewer` and `ViewerState`
- the viewer includes a live filename search overlay opened with `/`

The viewer requires a graphics driver supporting OpenGL 3.3 core or newer. Tiles,
text, overlays, and selection borders share a static quad VBO. Image tiles live
in texture arrays grouped by size and pixel format, so consecutive tiles in the
same array use one instanced draw with individual bounds, UV crops, and layers.
Partial tiles retain their exact dimensions and clamp-to-edge filtering.
Array pages start at four layers and grow up to 64; cache eviction reuses slots
and deletes empty pages. All pending draws finish submission before eviction.
Consecutive solid fills also use instancing; groups smaller than four keep the
ordinary drawing path. Both kinds of batch are capped at 1,024 rectangles and
flush at array changes or switches between tiles, fills, text, and outlines,
preserving alpha compositing order. Text and outlines reuse unchanged uniforms.
Overlay text textures are reused until their text changes. High-DPI windows use
the drawable pixel size for rendering and tile detail, keeping input and layout
in logical window coordinates.

## Project identity and existing caches

The project is now named **Gigaview**. Its Python package is named
`gigaview`, the application class is `GigaviewApp`, and the main command
is `gigaview`. The SDL application ID, default window title, launcher, temporary
file prefixes, and bundled preparation tool use the Gigaview name.

The repository retains the development history and branches from its predecessor,
`galapix-py`. The inherited CPU usage report is excluded from this repository's
history, so affected commit hashes differ from the original repository. The
rebrand is a commit on `main`; historical branches retain their original identity.
Gigaview continues the original Galapix Python-port lineage.

New installations default to `~/.gigaview`. Cache database schemas have not changed.
To reuse an existing cache, pass its directory or database path explicitly:

```bash
gigaview-view -d /path/to/existing-cache
```

No existing cache directories are moved or modified by the rebrand itself.
The convenience launcher is `scripts/gigaview-exe.py` and defaults to the
`gigaview` pyenv environment; use `--pyenv-env` to select another environment.

### Bundled preparation tool

The Python wheel includes `gigaview/bin/gigaview-prepare`. Its Rust/C source and lockfile
are included under `native/gigaview-prepare/`. To rebuild the bundled Linux tool,
install Rust/Cargo, a C compiler, and libjpeg development headers, then run:

```bash
make native-prepare
```

The native binary and Python CLI both use the same SQLite cache format. See
[native build instructions](native/gigaview-prepare/README.md).

## Commands

### Standalone entrypoints

After installation, these commands are available directly:

```bash
gigaview-view [options] <paths...>
gigaview-prepare [options] <paths...>
gigaview-clean [options] [paths...]
```

### Subcommand entrypoint

The `gigaview` command groups all functionality under subcommands:

```bash
gigaview view [options] <paths...>
gigaview prepare <paths...>
gigaview selfcheck <paths...>
gigaview list
gigaview check
gigaview cleanup [paths...]
```

### Global options

Available before the subcommand on `gigaview`:

- `-d`, `--database`: cache root, default `~/.gigaview`
- `-t`, `--threads`: worker count for prepare / background jobs
- `-p`, `--pattern`: regex path filter, can be passed multiple times
- `--ignore-pattern-case`: make `--pattern` filters case-insensitive
- `--validate-render`: for `view`, exit after the first textured frame in a live desktop session
- `--validation-timeout`: render validation timeout in seconds

The standalone commands expose the same relevant options directly on each command, except:

- `gigaview-clean` supports `-d`, `--database`, `-p`, `--pattern`, and `--ignore-pattern-case`
- `--validate-render` and `--validation-timeout` are only available on `gigaview-view` and on `gigaview` before the `view` subcommand

### View options

Available on `gigaview-view` and `gigaview view`:

- `-r`, `--title`: window title
- `-g`, `--geometry WxH`: initial window size
- `-f`, `--fullscreen`: start fullscreen
- `--sort {name,name-reverse,mtime,mtime-reverse,url,url-reverse}`: startup ordering for direct image views
- `--resort-on-change`: when the active sort is by mtime, reposition images after their cached metadata changes (enabled by the `gigaview-exe.py view` shortcut)
- `--exact-images`: load only the explicitly listed image paths, reusing cached entries and excluding other images in the database (used when duplicating a viewer)
- `--images-per-row N`: wrap after `N` images; default is auto-wrap into a square-ish grid
- `--spacing N`: row spacing multiplier, where `1` is the default gap
- `--case-insensitive-sort`: make name sorting (key `1`) case-insensitive
- `--background-color RRGGBB`: hex background color (e.g. `4b5262`)
- `--selection-border-color RRGGBB`: hex selection outline color (e.g. `B02A37`)
- `--show-filenames`: draw filename labels above visible images
- `--cpu-cache-mib MIB`: shared compressed tile cache budget across all images in this viewer; replaces the default per-image count and zoom-level pruning
- `--gpu-cache-mib MIB`: estimated tile texture allocation budget for this viewer; replaces the default idle-frame expiry
- `--generate-missing-tiles`: generate and cache missing tile levels as the viewer requests them (disabled by default)
- `--temp-cache`, `--preview`: preview the supplied images in a private temporary SQLite tile cache, deleted on exit
- `--prepare-interval SECONDS`: repeat preparation of the preview's images in the background (default `2`; `0` disables periodic preparation). Applies to `--preview` / `--temp-cache` views.
- `--rust`: accepted for compatibility; temporary caches are always prepared with the bundled Rust tool
- `--quit-key KEY`: replace the default `Esc` quit shortcut with a single-character key; uppercase letters require Shift (e.g. `Q` means `Shift+q`)

### Prepare options

Available on `gigaview-prepare` and `gigaview prepare`:

- `--jpeg-quality N`: JPEG quality for cached tiles (default 85)
- `--preserve-symlink-name`: when preparing symlinked images, cache entries under the symlink path instead of the resolved target path
- `--rust`: accepted for compatibility; SQLite caches are always prepared with the bundled Rust tool

### Notes

- `view` accepts image paths and directories
- `prepare` builds the full tile pyramid into the SQLite cache
- `cleanup` / `gigaview-clean` remove the whole cache if no paths are provided, or only matching cached images if paths/directories are provided
- `list` prints cached image URLs
- `check` reports whether cached file entries still match files on disk

## Install

```bash
pip install -e .
```

System dependencies are still required for:

- OpenGL
- SDL2

In this repo, the tested setup path is:

```bash
uv venv .uv-venv
uv pip install --python .uv-venv/bin/python -e .
```

To build an installable wheel package:

```bash
make wheel-devel
```

The wheel is written to `dist/`.

To build a standalone Linux executable with the same `view`, `prepare`, and
`clean` arguments and defaults as `gigaview-exe.py`:

```bash
make pyinstaller-deps
make pyinstaller
dist/gigaview-exe view --preview /path/to/image.jpg
```

`make pyinstaller` (or `make pyinstaller-onefile`) builds `dist/gigaview-exe`.
`make pyinstaller-onedir` builds `dist/onedir/gigaview-exe/gigaview-exe`.
Distribute the whole directory for the onedir build. Both builds include the
Rust preparation tool and run the Gigaview commands without a Python or pyenv
installation. The viewer still needs system SDL2 and OpenGL libraries.
`--pyenv-env` applies to external commands. The executable uses `PATH` for
external commands if the default pyenv environment is absent.

For a non-GUI smoke test of the core pipeline:

```bash
.uv-venv/bin/python -m gigaview.cli selfcheck \
  /path/to/image.jpg
```

For a live desktop render validation run that exits automatically after the
first textured frame:

```bash
.uv-venv/bin/python -m gigaview.cli --validate-render view /path/to/image.jpg
```

To profile rendering while panning and zooming:

```bash
gigaview-view --profile-render /path/to/images
# Equivalent subcommand form (the flag goes before "view"):
gigaview --profile-render view /path/to/images
```

Profiling writes cumulative statistics to stderr at most once per second while
rendering, plus a final report on exit. It reports mean/maximum CPU render time,
mean GPU elapsed time and completed GPU sample count, draw calls per frame,
texture upload count/bytes, instanced rectangle/tile counts and buffer upload bytes,
and CPU time spent preparing/uploading textures and submitting overlays.
CPU render time excludes shader setup, event processing and
buffer swapping/vsync; the first frames still include cache warm-up. Upload time
includes image decoding or text rasterization. Upload and overlay times are
parts of render time and can overlap each other, so they should not be added.
GPU elapsed time is measured with asynchronous timestamp pairs and can include
gaps while the CPU submits commands; it is not GPU utilization. Results may trail
CPU frames, and samples are skipped when all four query pairs are
pending. Profiling does not force additional frames or wait for GPU results.

Typical prepare run:

```bash
gigaview-prepare /path/to/images
```

Typical view run:

```bash
gigaview-view --sort name --show-filenames /path/to/images
```

### Tile cache budgets

Both budgets are optional positive whole numbers in MiB (1 MiB = 1,048,576 bytes).
Omitting an option preserves that cache's usual behavior: up to 192 compressed
tiles per image with pruning outside nearby zoom levels on the CPU, and texture
expiry after 120 unused rendered frames on the GPU.

For example, to retain more tiles while panning and changing zoom:

```bash
gigaview-exe.py view --cpu-cache-mib 256 --gpu-cache-mib 512 /path/to/images
```

With a CPU budget, images share a least-recently-used cache of compressed tile
payloads, including tiles from previous zoom levels. With a GPU budget, unused
textures remain cached until space is needed, and least-recently-used textures
are evicted first. Retained GPU tiles can be drawn even after their CPU copies
have been evicted. Budgets grow on demand; they do not reserve memory at startup.

GPU accounting includes allocated texture-array layers, including unused slots.
Textures used in the current frame stay alive until drawing completes, so a
viewport's working set can exceed the GPU target. Driver overhead, text textures,
Python objects, pending deliveries, temporary image decoding buffers, and SQLite
memory are outside these budgets; they are not limits on total RAM or VRAM.

Press `0` to toggle a live cache and runtime usage panel in the viewport. It shows
CPU compressed tile counts and MiB, pending requests and deliveries, GPU tile
payloads and allocated MiB, texture-array capacity, and active cache policies.
Figures are available with both default policies and explicit budgets. Close it
with `0` or `Esc`; scroll with the wheel, arrow keys, or `Page Up` / `Page Down`.
Press `c` to clear the caches without changing their budgets, including while
the panel is open. Child viewers inherit explicit
budgets, with each window maintaining its own independent caches.

### Live preview of specific images

Preview a single image or a set of image paths, with periodic tile preparation:

```bash
gigaview-view --preview --prepare-interval 1 image.jpg
gigaview-view --preview --prepare-interval 2 first.png second.jpg third.webp
gigaview view --preview --prepare-interval 0.5 first.png second.jpg
```

Only images loaded into this preview are prepared on subsequent runs. The
persistent cache is not modified. The bundled prepare tool checks the source
metadata and skips unchanged images; changed images receive new cached tiles.
The viewer's existing SQLite change detection then reloads those tiles and image
dimensions, preserving selections. Allow for the interval, preparation time, and
the viewer's refresh debounce before the updated image appears.

Preparation runs in the background. Each run finishes before the interval starts
again, so slow preparations never overlap. A failed run is reported on stderr and
retried after the interval, allowing a later save to recover from a temporarily
unreadable file. Closing the viewer cancels an active preparation before deleting
the temporary cache. Use `--prepare-interval 0` for one-time preparation only.

Windows opened with `o` / middle click also use this live temporary preview.
Duplicates of temporary previews retain preview mode and the configured interval.

## Viewer Controls

- `h` or the upper-right **Help** icon (question mark) opens the controls overlay. Close it with `h` or `Esc`, and scroll with the mouse wheel, arrow keys, or `Page Up` / `Page Down`. Available in keyboard selection mode. Close the search box before opening help.

Navigation:

- `Mouse wheel`: zoom around cursor
- `Left drag`: pan
- `Double left click`: fit the image under the pointer to the viewport. Repeat on the same image to center the clicked spot at 1:1, then repeat again to fit. A yellow border marks the focused image until you pan or zoom.
- **Reset zoom** (outward arrows, left of **Find**): fit all images in the current view, respecting the filename filter
- `Arrow keys`: pan
- `i` / `j` / `k` / `l`: pan up / left / down / right
- `Ctrl+Arrow keys`: faster pan
- `w`: zoom in
- `s`: zoom out
- `Ctrl+w` / `Ctrl+s`: faster zoom
- `x`: zoom to selection, or whole workspace if nothing is selected
- `n`: zoom to original size (1:1 pixel mapping) centered on selected image

Selection and editing:

- `Right click`: select topmost image under cursor
- `Ctrl+Right click`: add or remove image from the current selection
- `Ctrl+Shift+Left drag`: draw a rectangle and select every image it touches on release. The rectangle replaces the selection within the current filter. Press `Esc` while dragging to cancel.
- `Ctrl+e`: enter or exit keyboard selection mode; exiting clears the current selection
    - `Arrow keys` or `i` / `j` / `k` / `l`: move the keyboard selection cursor
    - `Shift+Arrow keys` or `Shift+i` / `Shift+j` / `Shift+k` / `Shift+l`: pan the viewport
    - `Enter`: add or remove the focused image from the current selection
    - `o`: open selected images while staying in keyboard selection mode
    - A bottom-left badge indicates selection mode; selected images are tinted green and the focused image is tinted yellow
- `/` or the upper-right **Find** icon (magnifying glass) opens live filename search. Typing filters visible images immediately.
    - Patterns are case-insensitive regular expressions matched against filenames, e.g. `cat|dog`, `^holiday`, or `\.png$`; escape special characters to match them literally, e.g. `photo\[1\]`
    - Invalid or incomplete regexes show an error and no results until corrected; selections are preserved
    - Also works in keyboard selection mode, preserving the mode and current selection
    - `Backspace`: delete one search character while the search box is open
    - `Ctrl+w`: delete the last search word and keep the search box open
    - `Enter` or left click anywhere in the viewer closes the search box and keeps the current filter
    - `Esc`: close the search box and clear the current filter
    - Selections persist across searches and returning to the full view; selection clicks in filtered results preserve selections hidden by the filter
- `F5`: refresh selected images from disk / database
- `d`: toggle a scrollable details panel for selected images. It shows the full path, symlink target and resolved path, file size, pixel dimensions, megapixels, aspect ratio, file type/MIME, color mode/channels, DPI when present, timestamps, and permissions. Multiple selections appear in separate sections. With no selection in keyboard selection mode, it shows the focused image; otherwise it explains how to select one. `d` or `Esc` closes the panel; wheel, arrows, and `Page Up` / `Page Down` scroll. Close the search box first; `Shift+d` remains the duplicate shortcut.
- `o` or `Middle click`: open selected images in a separate viewer window inheriting current view options
- `D` (`Shift+d`): open a duplicate viewer with the full current workspace image set, including images hidden by search. The title ends in `(duplicate)`. Inherits current view options and works in keyboard selection mode; close the search box first.

Layout and ordering:

- `1`: sort by name and relayout
- `Shift+1`: reverse sort by name and relayout
- `2`: sort by file mtime and relayout
- `Shift+2`: reverse sort by file mtime and relayout
- `3`: sort by path and relayout
- `Shift+3`: reverse sort by path and relayout

Display and debug:

On Linux with glibc, unused heap memory is automatically returned to the OS one second after background image jobs finish, at most once every five seconds. This preserves live image and texture caches.

- `b`: cycle background color forward
- `Shift+b`: cycle background color backward
- `F1`: toggle status overlay in the window title
- `c`: clear CPU tile caches and OpenGL textures
    - On Linux with glibc, also return unused heap pages to the OS with `malloc_trim(0)` to reduce retained RSS. Visible tiles reload on redraw; other allocators and platforms skip the trim.
- `Space`: print visible image URLs to the terminal
- `0`: toggle the cache and runtime usage panel; `0` or `Esc` closes it. Scroll with the mouse wheel, arrow keys, or `Page Up` / `Page Down`. Available in keyboard selection mode; close the search box first.

Quit:

- `Esc`: exit viewer
- configured `--quit-key`: exit viewer instead of `Esc`

## Notes

- Image details read file headers when the panel opens, without decoding the full
  image. Use the copy buttons beside **Filename**, **Full path**, and
  **Resolved path** to copy the value shown. The buttons use
  Font Awesome when installed and show **Copy** otherwise.
  Close and reopen the panel to refresh metadata. Missing files and broken links
  are reported; cached dimensions/type are shown when available. Symlinks supplied
  directly or through directories retain their input paths for the details panel,
  while the viewer continues to use its existing cache identities.
- Image delivery processing is notification-driven: idle updates no longer check
  every image's empty queues. Hidden images continue receiving deliveries.
- The viewer waits for input or background notifications while idle. SQLite cache
  changes are still checked every 0.5 seconds; held navigation keys, animations,
  and focus warm-up retain fast updates.
- Tiles are stored as JPEG blobs in SQLite.
- Cached tile JPEG quality is `Q=85` with metadata stripped.
- `prepare` now prints a summary including discovered files, skipped files, prepared files, stored tile count, and elapsed time.
- The renderer supports:
  - exact tile rendering
  - higher-resolution child-tile fallback
  - lower-resolution parent-tile fallback
  - proactive coarse parent requests
  - scale-aware cache pruning
  - cancellable in-flight tile requests
- The viewer supports:
  - startup sorting by file name or mtime
  - centered multi-row initial layouts
  - configurable row spacing and row limits
  - selection
  - selection-aware zoom
  - background cycling
  - title-based status overlay
  - optional filename labels above images
  - live render validation mode
  - automatic live reload when displayed image tiles are replaced in the SQLite cache

While a viewer is open, it checks SQLite for commits from other connections every
0.5 seconds. After writes settle for 0.5 seconds, it compares cached metadata and
tile contents in the database worker and reloads changed images, including changes
that leave file metadata untouched. Images outside the view are checked when they
return; `--resort-on-change` also monitors hidden images during mtime sorting.
If an update triggers a resort while search is filtering the workspace, returning
to the full view rebuilds its layout in the updated order instead of restoring
positions from before the search.
Normal database views also discover newly prepared images after cache writes
settle and their thumbnail tile is available. New images respect startup path
patterns and the active sort; images removed from the workspace are not re-added.
Cleaning a cached file entry or deleting all its tiles also removes that image
from an open normal database view, including when hidden by search. Its pending
tile requests are aborted and cached textures released. Preparing the image again
allows it to reappear. Other selections are preserved; clearing an in-memory cache
with `c` does not remove images. Changed metadata awaiting new tiles is deferred
to avoid treating an in-progress preparation as a cache cleanup.
Discovery runs in the database worker after revision changes, not on every idle
update. Exact-image duplicates and temporary previews keep their explicit image
sets rather than importing other cache entries.
Source-file edits become visible once a preparation process updates the same cache.
The OpenGL core renderer flushes queued draws before releasing changed images'
texture-array layers, preserving other images that share a texture page.
