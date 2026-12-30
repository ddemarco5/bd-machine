# Known bugs

Open bugs as of 2026-12-29, worst first within each section. To be revisited after the
upcoming design changes, so check that each one still applies before fixing it.

Code is referred to by function, since line numbers will move. The suggested fixes are
ideas that haven't been agreed on.

Fixed bugs are removed, and the others keep their number.

## Wrong output without an error

### 1. Config edits are only partly applied to a saved project

Once `<name>.pkl` exists, project options in the YAML are applied on every run, but:

- Edits to an existing file are ignored. Files are matched by `ep_num` or output filename, so
  renaming one without an `ep_num` counts as adding a new one.
- Removing a project option keeps its old value instead of going back to the default.
- Adding a file after the scan crashes with `AttributeError: 'NoneType' object has no
  attribute 'audio_tracks'`.
- Results from earlier passes are kept. Raising `target_size` after a pass that hit the old
  target marks the project as done without encoding anything.

**Where:** `build_project_from_yaml` in `project_loader.py`, `Project.load_or_build` and
`Project.add_file` in `project.py`

**Workaround:** delete `<name>.pkl` after changing the config.

**Suggested fix:** save the config with the project, and refuse to resume if it changed,
listing what's different.

### 2. Projects that share a `work_dir` overwrite each other's files

Intermediate files are named by position in the project only (`vid1.mkv`, `aud1.mkv`, `sub1.srt`). If
a project is stopped and another one uses the same `work_dir`, resuming the first can mux the
other's video. `./profile`, used for the test encodes, is shared by everything run from the
same directory.

**Status:** two projects were confirmed to use the same `vid1.mkv`. Resuming with the wrong
video follows from the code, but wasn't run.

**Where:** `encode_video`, `encode_audio` and `extract_elementary_dts_audio` in `commands.py`,
`Project.extract_subs_and_fonts` and `Project.profile_crf_curve` in `project.py`

**Workaround:** give each project its own `work_dir`, and only run one at a time from the same
directory.

**Suggested fix:** put each project's files in `work_dir/<project name>/`, including the test
encodes.

### 11. Some audio loses its offset from the video

Audio that starts later than the video is moved to the start, putting it out of sync by that
amount. Measured with audio that starts 0.5 seconds late:

| Source | What happens to the audio | Offset |
| --- | --- | --- |
| `.mp4` | kept as it is | lost |
| `.ts` | re-encoded | lost |
| `.mkv` | DTS core extracted from DTS-HD | lost |
| `.mkv`, `.ts` | kept as it is | fine |
| `.mkv`, `.mp4` | re-encoded | fine |

**Where:** `mux_mkv`, `encode_audio` and `extract_elementary_dts_audio` in `commands.py`

**Workaround:** remux `.mp4` and `.ts` sources to `.mkv` first. There's none for DTS-HD.

**Suggested fix:** read the offset when scanning, and pass it to mkvmerge with `--sync`.

### 12. Burned in image subtitles are far too bright in HDR

PGS and VobSub are drawn at the top of the PQ range, about 10,000 nits. Text subtitles are
dimmed to about 200 nits, but that works by changing the colors in the subtitle file. Affects
HDR sources that are kept in HDR.

**Where:** `_image_subs_graph` in `commands.py`

**Workaround:** use text subtitles, or `hdr: false`.

**Suggested fix:** convert the subtitles to PQ before the overlay, with ffmpeg's `zscale` filter
and `npl=203`. A trial of this measured about 200 nits.
