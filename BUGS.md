# Known bugs

Open bugs as of 2026-12-29, worst first within each section. To be revisited after the
upcoming design changes, so check that each one still applies before fixing it.

Code is referred to by function, since line numbers will move. The suggested fixes are
ideas that haven't been agreed on.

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

### 3. Burned in subtitles are far too bright in HDR projects

White text is drawn at the top of the PQ range, which is about 10,000 nits (measured a 10-bit
luma of 939, where 940 is the maximum). Affects HDR sources that are kept in HDR, which is the
default for `UBP_X700`, with either `hardsub: true` or the `hardsub_*` file options.
`example.yaml` uses this combination.

**Where:** the `subtitles` filter in `encode_video`, `commands.py`

**Suggested fix:** dim the subtitles to normal white, about 200 nits, when keeping HDR.

### 4. `hdr: true` is accepted for 8-bit profiles

`BDP_S3700` converts HDR to SDR by default, but setting `hdr: true` on the project or a file
overrides that. An HDR source is then encoded to 8-bit H.264 without being converted to SDR,
which a 1080p SDR player can't show correctly.

**Where:** nothing checks `Project.keeps_hdr` against the profile's `pixel_format`

**Suggested fix:** refuse the combination at startup.

### 5. A profile's `resolution` is never used

4K sources stay 4K with `BDP_S3700`, which is a 1080p player.

**Where:** `PlayerProfile.resolution` in `constants.py` isn't read anywhere

**Workaround:** set `scalestring: "1920:-2"`.

**Suggested fix:** scale down when the source is larger than the profile allows, unless
`scalestring` is set.

### 6. Audio and subtitle tracks are always tagged as English

The language is hardcoded to `eng`, whatever the source track's language is.

**Where:** `mux_mkv` in `commands.py`

**Suggested fix:** copy the language from the source track, with an option to override it.

## Crashes and dead ends

### 7. Crash when an audio track's size is unknown

`TypeError: unsupported operand type(s) for +=: 'int' and 'NoneType'` when MediaInfo doesn't
report a `stream_size`. Seen with AAC audio in `.mkv` and `.ts` files made by ffmpeg. The same
audio in an `.mp4`, and AC-3 in all three, were fine.

**Where:** the second loop of `Project.process_audio` in `project.py`

**Workaround:** for `.mkv` files, `mkvpropedit <file> --add-track-statistics-tags` should add
the missing size. This changes the source file, and wasn't tested on one.

**Suggested fix:** work it out from the bitrate and duration, and measure the track if the
bitrate is missing too.

### 8. Sources with only image subtitles can't be processed

PGS and VobSub subtitles aren't supported, `sub_track` defaults to 0, and there's no way to
leave subtitles out: `sub_src: null` falls back to the video file. The project stops with
"Can't convert bitmap subtitles", and only after the audio has been processed.

**Where:** `Project._resolve_stream` and `Project.extract_subs_and_fonts` in `project.py`,
`extract_sub_track` in `commands.py`

**Workaround:** point `sub_src` at a text subtitle file.

**Suggested fix:** allow `sub_track: none`, and check the format when scanning. PGS could
also be muxed as it is when it isn't being burned in, if the player supports it.

### 9. An unreadable config gives a traceback

A config that doesn't exist (`FileNotFoundError`) or isn't valid YAML (`yaml.YAMLError`) shows a
traceback instead of a message. The likely cause of the second is a Windows path in double
quotes, such as `"C:\Movies"`.

**Where:** the start of `build_project_from_yaml` in `project_loader.py`

**Suggested fix:** raise a `PipelineError` for both.

## Wasted time

### 10. Resuming without the CRF hint starts at CRF 1

If a project is started with a CRF hint and stopped during its first encode, running it again
without the hint starts a pass at CRF 1, which is slow and far too big. The hint skipped
profiling, so the starting CRF is estimated from curves that have no data.

**Where:** `Project.approach_threshhold` and `Project.calc_target_crf` in `project.py`

**Workaround:** pass the hint again when resuming.

**Suggested fix:** save the hint with the project, or profile first if a source has no data.
