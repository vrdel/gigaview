# Gigaview native preparation tool

This Rust/C component prepares the SQLite tile pyramids used by Gigaview.
It is the source for the executable bundled at `gigaview/bin/gigaview-prepare`.

Requirements for the bundled Linux build are Rust/Cargo, a C compiler, and
libjpeg development headers. Build from the repository root with:

```bash
make native-prepare
```

The Cargo lockfile pins dependency versions. The target directory is ignored by
Git; only sources, the lockfile, and the bundled release executable are tracked.
The source is also included in the Python source distribution.

The code was imported from the local native preparation project matching the
previously bundled executable (verified with identical SHA-256 checksums), then
rebranded. Existing SQLite cache layouts and stored image URLs are unchanged.
The project remains licensed under GPL-3.0-or-later; see the repository LICENSE.
