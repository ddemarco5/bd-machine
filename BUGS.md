# Known bugs

Open bugs as of 2026-12-29, worst first within each section. To be revisited after the
upcoming design changes, so check that each one still applies before fixing it.

Code is referred to by function, since line numbers will move. The suggested fixes are
ideas that haven't been agreed on.

Fixed bugs are removed, and the others keep their number.

## Wrong output without an error

### 12. Burned in image subtitles are far too bright in HDR

PGS and VobSub are drawn at the top of the PQ range, about 10,000 nits. Text subtitles are
dimmed to about 200 nits, but that works by changing the colors in the subtitle file. Affects
HDR sources that are kept in HDR.

**Where:** `_image_subs_graph` in `commands.py`

**Workaround:** use text subtitles, or `hdr: false`.

**Suggested fix:** convert the subtitles to PQ before the overlay, with ffmpeg's `zscale` filter
and `npl=203`. A trial of this measured about 200 nits.
