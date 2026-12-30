# Known bugs

Open bugs as of 2026-12-29, worst first within each section. To be revisited after the
upcoming design changes, so check that each one still applies before fixing it.

Code is referred to by function, since line numbers will move. The suggested fixes are
ideas that haven't been agreed on.

Fixed bugs are removed, and the others keep their number.

## Wrong output without an error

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

### 12. Burned in image subtitles are far too bright in HDR

PGS and VobSub are drawn at the top of the PQ range, about 10,000 nits. Text subtitles are
dimmed to about 200 nits, but that works by changing the colors in the subtitle file. Affects
HDR sources that are kept in HDR.

**Where:** `_image_subs_graph` in `commands.py`

**Workaround:** use text subtitles, or `hdr: false`.

**Suggested fix:** convert the subtitles to PQ before the overlay, with ffmpeg's `zscale` filter
and `npl=203`. A trial of this measured about 200 nits.
