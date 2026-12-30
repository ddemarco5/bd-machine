import os
import re
from pathlib import Path

import constants
from errors import PipelineError
from runner import FFMPEG_PROGRESS_ARGS, run_tool
from ui import UIManager


def _run(command, ui_manager: UIManager, task: str, on_line=None, on_progress=None, warning_code=None) -> None:
    """Run `command`, showing its output in the UI (or passing each line to `on_line`).

    Raises PipelineError if it fails. `task` says what we were doing, for that
    message. `warning_code` is an exit code that means it worked, with warnings.
    """
    str_command = [str(c) for c in command]
    tool = str_command[0]
    try:
        result = run_tool(str_command, on_line or ui_manager.log_tool, on_progress)
    except FileNotFoundError as e:
        raise PipelineError(f"{task} failed: couldn't find {tool}, is it installed and on the PATH?") from e
    if result == 0:
        return
    if result == warning_code:
        print(f"{tool} finished with warnings, continuing")
        return
    raise PipelineError(f"{task} failed: {tool} exited with code {result}")

def _ffmpeg_command(infile, args, outfile, global_args=()) -> list:
    """Wrap `args` (the output options) in the parts every ffmpeg call shares."""
    return ["ffmpeg", "-y",
            "-v", "error",
            "-hide_banner",
            *global_args,
            *FFMPEG_PROGRESS_ARGS,
            "-i", infile.absolute(),
            *args,
            outfile.absolute()]

def _run_ffmpeg(command, ui_manager: UIManager, task: str, duration_ms: float = 0) -> None:
    """Run a command from _ffmpeg_command. `duration_ms` is how long its output will
    be, leave it out to not move the file's progress bar.
    """
    def show_progress(progress):
        ui_manager.update_encode_stats(progress, duration_ms)
        if duration_ms > 0:
            ui_manager.update_file_progress(min(100.0, progress.position_ms / duration_ms * 100))

    if duration_ms > 0:
        ui_manager.update_file_progress(0.0)
    try:
        _run(command, ui_manager, task, on_progress=show_progress)
    finally:
        ui_manager.update_encode_stats(None)

# "Progress: 47%", in whichever language MKVToolNix is using
MKVTOOL_PROGRESS = re.compile(r"\D*(\d{1,3})\s*%")

def _run_mkvtool(command, ui_manager: UIManager, task: str, show_progress=True) -> None:
    """Run an MKVToolNix command, which exit 1 for "finished, with warnings". Its
    progress moves the file's progress bar, unless `show_progress` is off.
    """
    def show_line(line):
        match = MKVTOOL_PROGRESS.fullmatch(line)
        if not match:
            ui_manager.log_tool(line)
        elif show_progress:
            ui_manager.update_file_progress(float(match[1]))

    _run(command, ui_manager, task, on_line=show_line, warning_code=1)

def _escape_filter_path(path) -> str:
    """Escape a path for use as an option value inside an ffmpeg filtergraph.

    ffmpeg unescapes twice: once for the filter's option list, then once for
    the filtergraph itself. https://ffmpeg.org/ffmpeg-filters.html#Notes-on-filtergraph-escaping
    """
    option = re.sub(r"([\\':])", r"\\\1", path.absolute().as_posix())
    return re.sub(r"([\\'\[\],;])", r"\\\1", option)

# Differences smaller than this (in ms) are normal, and not noticeable
MIN_AUDIO_OFFSET = 10

def _read_start(src, stream, ui_manager: UIManager) -> float | None:
    """When a stream such as "a:0" starts, in ms. None if there's no such stream."""
    starts = []
    def add_start(line):
        try:
            starts.append(float(line.rstrip(",")) * 1000)
        except ValueError: # "N/A", or a warning
            ui_manager.log_tool(line)

    _run(["ffprobe", "-v", "error",
          "-select_streams", stream,
          "-show_entries", "stream=start_time",
          "-of", "csv=p=0",
          src.absolute()], ui_manager, f"Reading the start time of {src.name}", on_line=add_start)
    return starts[0] if starts else None # transport streams list it twice

def read_audio_offset(file, work_dir, ui_manager: UIManager) -> float | None:
    """When a file's audio starts compared to its video, in ms. None if unknown."""
    if not file.audio_info.video_tracks:
        # There's nothing to compare with, so go by the audio's own timing
        return read_muxed_audio_start(file, work_dir, ui_manager)
    video = _read_start(file.aud_src, "v:0", ui_manager)
    audio = _read_start(file.aud_src, f"a:{file.aud_track}", ui_manager)
    return None if video is None or audio is None else audio - video

def read_muxed_audio_start(file, work_dir, ui_manager: UIManager) -> float | None:
    """When the source's audio starts after mkvmerge copies it without the video, in ms.
    None if mkvmerge can't read it.

    Some containers keep their start and others don't, so this tries it on the first minute.
    """
    sample = work_dir / f"start{file.number}.mka"
    end = 60 + max(0, int((file.aud_offset or 0) / 1000))
    # mkvmerge can't split FLAC, so that takes the whole track
    is_flac = file.audio_info.audio_tracks[file.aud_track].format == "FLAC"
    split = [] if is_flac else ["--split", f"parts:00:00:00-{end // 3600:02}:{end // 60 % 60:02}:{end % 60:02}"]
    _run_mkvtool(["mkvmerge",
                  "--output", sample.absolute(),
                  "--audio-tracks", str(file.get_aud_tracknum_absolute()),
                  "--no-video", "--no-subtitles", "--no-chapters", "--no-attachments",
                  *split,
                  file.aud_src.absolute()], ui_manager, f"Checking the audio of {file.title}", show_progress=False)
    try:
        return _read_start(sample, "a:0", ui_manager)
    except PipelineError: # ffprobe can't open a file without any tracks
        return None
    finally:
        sample.unlink(missing_ok=True)

def _audio_sync(file, ui_manager: UIManager) -> int:
    """How many ms to move the audio by when muxing, to start as far from the video as in the source."""
    if file.aud_offset is None or file.aud_start is None:
        return 0
    video = _read_start(file.vid_enc, "v:0", ui_manager) or 0
    sync = round(video + file.aud_offset - file.aud_start)
    return sync if abs(sync) >= MIN_AUDIO_OFFSET else 0

def encode_audio(file, out_path, profile, ui_manager: UIManager) -> Path:
    filename = "aud" + str(file.number) + ".mkv"
    
    command = _ffmpeg_command(file.aud_src, [
        "-c:a", profile.audio_codec,
        #"-b:a", profile.audio_bitrate,
        "-q:a", profile.audio_qual,
        "-ac", "2",
        "-map", "a:" + str(file.aud_track),
        # Whether ffmpeg keeps the offset depends on the container. Always start at 0, mux_mkv adds it back
        "-af", "asetpts=PTS-STARTPTS",
        "-map_metadata", "-1",
    ], out_path / filename)
    _run_ffmpeg(command, ui_manager, f"Encoding audio for {file.title}", file.duration_src)
    # ffmpeg aac bug, stream size isn't correctly written to output file.
    # we need to run mkvpropedit to manually correct this.
    # This is safe to do blindly because the tool is included with mkvtoolsnix
    command = ["mkvpropedit",
               (out_path / filename).absolute(),
               "--add-track-statistics-tags"]
    # This follows straight after the encode, so leave the bar where it ended
    _run_mkvtool(command, ui_manager, f"Tagging audio for {file.title}", show_progress=False)
    return out_path / filename

def measure_audio(file, ui_manager: UIManager) -> int:
    """The size of a file's audio track in bytes. This reads the whole source."""
    size = 0
    def add_packet(line):
        nonlocal size
        packet = line.rstrip(",")
        if packet.isdigit():
            size += int(packet)
        else:
            ui_manager.log_tool(line)

    _run(["ffprobe", "-v", "error",
          "-select_streams", f"a:{file.aud_track}",
          "-show_entries", "packet=size",
          "-of", "csv=p=0",
          file.aud_enc.absolute()], ui_manager, f"Measuring the audio of {file.title}", on_line=add_packet)
    if not size:
        raise PipelineError(f"{file.title}: audio track {file.aud_track} of {file.aud_enc} is empty")
    return size

def extract_elementary_dts_audio(file, out_path, ui_manager: UIManager) -> Path:
    filename = "aud" + str(file.number) + ".dts"
    
    command = _ffmpeg_command(file.aud_src, [
        "-map", "a:" + str(file.aud_track),
        "-c:a", "copy",
        "-bsf:a", "dca_core",
    ], out_path / filename)
    _run_ffmpeg(command, ui_manager, f"Extracting DTS audio for {file.title}", file.duration_src)
    return out_path / filename

# Everything describing an HDR picture that ffmpeg carries along with each frame
HDR_SIDE_DATA = ("MASTERING_DISPLAY_METADATA", "CONTENT_LIGHT_LEVEL", "DYNAMIC_HDR_PLUS", "DYNAMIC_HDR_VIVID",
                 "DOVI_RPU_BUFFER", "DOVI_METADATA", "AMBIENT_VIEWING_ENVIRONMENT")


# Only used for the files made by extract_image_subs, so it tells them apart from text
IMAGE_SUBS_SUFFIX = ".mks"

def _subs_to_hdr(file, alpha_mode) -> str:
    """Filters that convert drawn subtitles (in RGB) from SDR to the kind of HDR that `file` uses.

    This makes white 203 nits, which is what HDR video uses for white text and graphics
    (ITU-R BT.2408). libplacebo's inverse_tonemapping would stretch it to 10,000 nits.
    """
    transfer = "arib-std-b67" if file.source_hlg else "smpte2084"
    return (f"setparams=range=full:color_primaries=bt709:color_trc=bt709:colorspace=gbr:alpha_mode={alpha_mode},"
            f"libplacebo=colorspace=bt2020nc:color_primaries=bt2020:color_trc={transfer}:range=limited"
            ":alpha_mode=straight:format=yuva420p10le")

def _hdr_text_subs_graph(file, filters, subtitles) -> str:
    """An ffmpeg filtergraph that applies `filters` to the video, and then draws text subtitles
    on top in HDR. `subtitles` is the filter that draws them.

    That filter can only draw SDR colors, so it gets an empty picture of its own. Its "alpha"
    option makes anything see-through too faint, so draw on both black and white instead: the
    more the results differ, the more see-through it is.
    """
    # ffmpeg adjusts the colors for SDR video if the file has any other matrix, or none
    subtitles += ":force_style=YCbCr Matrix=None"
    return ";".join([
        # Without a format, scaling would change the video to the 8-bit RGB that we use for the subtitles
        f"[0:v:{file.vid_track}]{','.join([*filters, 'format=yuv420p10le'])},split[video][copy]",
        # The HDR metadata is about the video, so don't let it affect the subtitles
        "[copy]sidedata=mode=delete,format=gbrp,lutrgb=r=0:g=0:b=0,split[black][copy2]",
        f"[black]{subtitles},split[color][on_black]",
        f"[copy2]negate,{subtitles},extractplanes=g[on_white_g]",
        "[on_black]extractplanes=g[on_black_g]",
        "[on_white_g][on_black_g]lut2=c0='255-max(x-y,0)'[alpha]",
        f"[color][alpha]alphamerge,{_subs_to_hdr(file, 'premultiplied')}[subs]",
        "[video][subs]overlay=format=yuv420p10[out]"])

def _image_subs_graph(file, profile, filters, hdr) -> str:
    """An ffmpeg filtergraph that applies `filters` to the video, and then draws the image
    subtitles from the second input on top. `hdr` is whether the result is HDR."""
    # The overlay's "auto" format would lower 10-bit video to 8-bit
    subs_format, overlay_format = ("yuva420p10le", "yuv420p10") if profile.is_10_bit else ("yuva420p", "yuv420")
    matrix = "bt709" if file.resolution[1] > 576 else "bt601"
    convert = f",format=gbrap,{_subs_to_hdr(file, 'straight')}" if hdr else f":out_color_matrix={matrix},format={subs_format}"
    return ";".join([
        f"[0:v:{file.vid_track}]{','.join(filters) or 'null'},split[video][copy]",
        # The subtitles have to fit in the final picture, and one frame is enough to know its size
        "[copy]trim=end_frame=1[size]",
        # ffmpeg repeats each picture 1 microsecond before the next. libplacebo can't tell frames that
        # close apart, and would leave subtitles on screen. The real ones are at whole milliseconds
        "[1:s:0]select='lt(mod(pts,1000),999)'[pictures]",
        f"[pictures][size]scale=w=rw:h=rh:force_original_aspect_ratio=decrease{convert}[subs]",
        # The last subtitle can stay up until long after the video, so stop when that ends
        f"[video][subs]overlay=x=(W-w)/2:y=(H-h)/2:format={overlay_format}:shortest=1[out]"])

# The encode settings deliberately have no defaults, so a caller can't leave one out unnoticed
def encode_video(file, out_path, profile, crf, hardsub, fontsdir, ui_manager: UIManager, *,
                 cropstring, scalestring, videotune, keephdr, two_pass,
                 start_time=None, stop_time=None) -> Path:
  
    # TODO: for dolby vision this will need to be changed to ts or mp4 (depending on audio)
    outfile = out_path / ("vid" + str(file.number) + ".mkv")
    use_nvenc = profile.video_codec == "hevc_nvenc"
    tonemap = file.source_hdr and not keephdr
    hdr = file.source_hdr and keephdr

    # build the level-setting string based on the encoder chosen
    if profile.video_codec == "libx264" or \
       profile.video_codec == "hevc_nvenc":
        level = ["-level", profile.video_level]
    elif profile.video_codec == "libx265":
        # TODO: these levels are hardcoded for 5.1, put some logic in to adjust accordingly
        level = ["-x265-params", f"level-idc={profile.video_level}:vbv-bufsize=160000:vbv-maxrate=160000"]
        if hdr and not file.source_hlg: # it's made for PQ
            level[-1] = level[-1] + ":hdr-opt=1"
    else:
        raise PipelineError(f"Don't know how to set the level for encoder '{profile.video_codec}'")
        
    # Choose the correct hwinit args
    gpustring = "vulkan=vk0"
    if os.name != "nt":
        # This is a fix for the intel vulkan mesa drivers not playing nice with multiplane
        gpustring += ",disable_multiplane=1"
    
    if use_nvenc:
        if two_pass:
            # crf holds the target video bitrate (bps). Open maxrate/bufsize to the
            # level max so the multipass algorithm can allocate bits freely.
            rate_args = ["-b:v", str(int(crf)),
                         "-maxrate", profile.video_max_bitrate,
                         "-bufsize", profile.video_max_bitrate,
                         "-tier", "high",
                         "-tune", "uhq",
                         "-multipass", "fullres",
                         "-b_ref_mode", "middle",
                         "-lookahead_level", "auto"]
        else:
            # NVENC -cq is 8.8 fixed-point but the driver only honors the top 2 bits
            # of the fractional byte (see constants.NVENC_CQ_STEP). Quantize here so
            # every caller passes a value the encoder can actually act on.
            crf = round(crf / constants.NVENC_CQ_STEP) * constants.NVENC_CQ_STEP
            # Without a maxrate the driver limits us to around 35 Mbps, which makes every CQ
            # below about 20 come out nearly the same.
            # There's no bufsize, as ffmpeg ignores it in CQ mode.
            # Measured on 4k film, uhq's temporal filter (a denoiser) costs 5-8% more bitrate for
            # the same quality, b_ref_mode "middle" 1-2% more than "each", and multipass 1-2% more
            # than leaving it off.
            rate_args = ["-cq", str(crf),
                         "-maxrate", profile.video_max_bitrate,
                         "-tune", "uhq",
                         "-tier", "high",
                         "-tf_level", "0",
                         "-b_ref_mode", "each",
                         "-lookahead_level", "3"]
        encoder_args = [
            # "-pix_fmt", profile.pixel_format,
            *level,
            "-rc", "vbr",
            *rate_args,
            "-preset", "p7",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
            "-profile:v", "main10",
            "-highbitdepth", "1", # 8-bit sources stay 8-bit without this, even with main10
            "-rc-lookahead", "40",
        ]
    else:
        encoder_args = [
            "-pix_fmt", profile.pixel_format,
            *level,
            "-crf", str(crf),
            # "-preset", "veryslow",
            "-preset", "slow",
            # "-tune", "animation",
        ]

    filters = []
    if file.interlaced:
        print("Interlaced file detected, deinterlacing")
        filters.append("yadif=mode=0:parity=-1:deint=all")

    if cropstring:
        print(f"Cropstring detected: {cropstring}")
        filters.append(f"crop={cropstring}")

    if scalestring:
        print(f"Scalestring detected: {scalestring}")
        filters.append(f"scale={scalestring}")
    elif any(size > limit for size, limit in zip(file.resolution, profile.resolution)):
        print(f"Source is {file.resolution}, scaling down to fit in {profile.resolution}")
        max_width, max_height = profile.resolution
        # iw and ih are the size after cropping, which could already be small enough
        filters.append(f"scale=w='min(iw,{max_width})':h='min(ih,{max_height})'"
                       ":force_original_aspect_ratio=decrease:force_divisible_by=2")

    if tonemap:
        print("HDR detected, using libplacebo to convert to SDR")
        filters += ["hwupload",
                    f"libplacebo=tonemapping=auto:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=limited:deband=true:gamut_mode=desaturate:format={profile.pixel_format}",
                    "hwdownload",
                    f"format={profile.pixel_format}"]
        # The encoder would write these to our SDR file. libplacebo reads them, so this goes last
        filters += [f"sidedata=mode=delete:type={type}" for type in HDR_SIDE_DATA]
    elif hdr:
        print("HDR source detected and our target video will also be hdr")

    # These go after tonemapping, which would make the rest of the picture darker to fit bright text
    image_subs = None
    hdr_text_subs = None
    if ((hardsub and file.sub_enc) or 
        file.hardsub_enc):
        if hardsub:
            print("Burning in sub_track")
            sub_source = file.sub_enc
        else:
            print("Burning in hardsub_track")
            sub_source = file.hardsub_enc
        if sub_source.suffix == IMAGE_SUBS_SUFFIX:
            image_subs = sub_source
        else:
            subpath = _escape_filter_path(sub_source)
            fontpath = _escape_filter_path(fontsdir)
            subtitles = f"subtitles=filename={subpath}:fontsdir={fontpath}"
            if hdr:
                hdr_text_subs = subtitles
            else:
                filters.append(subtitles)

    # nvenc only needs the vulkan device for libplacebo, which converts HDR to SDR and subtitles to HDR
    use_libplacebo = tonemap or hdr_text_subs or (hdr and image_subs)
    hwinit = ["-init_hw_device", gpustring] if use_libplacebo or not use_nvenc else []

    video_args = ["-map", "v:" + str(file.vid_track)]
    if image_subs:
        # Without -seek_timestamp, ffmpeg moves the first subtitle to the start of the video
        video_args = ["-seek_timestamp", "1", "-i", image_subs.absolute(),
                      "-filter_complex", _image_subs_graph(file, profile, filters, hdr),
                      "-map", "[out]"]
    elif hdr_text_subs:
        video_args = ["-filter_complex", _hdr_text_subs_graph(file, filters, hdr_text_subs), "-map", "[out]"]
    elif filters:
        video_args += ["-vf", ",".join(filters)]

    # Options that only apply to some files or projects
    extra_args = []

    # Add the rate if it's specificed in the file
    if file.framerate:
        print("adding framerate " + file.framerate)
        extra_args += ["-r", file.framerate]

    # Add a start time if specified
    if start_time and file.duration_src:
        print(f"adding a start time of {start_time}")
        extra_args += ["-ss", str(start_time)]

    # Add a stop time if our video duration exceeds what is specified
    if stop_time and file.duration_src:
        print("adding a stop time of " + stop_time)
        extra_args += ["-t", stop_time]

    # Add a video tune option if provided
    if videotune:
        print(f"adding a video tune option of '{videotune}'")
        extra_args += ["-tune", videotune]

    command = _ffmpeg_command(file.vid_src, [
        *video_args,
        "-c:v", profile.video_codec,
        *encoder_args,
        "-map_metadata", "-1",
        *extra_args,
    ], outfile, global_args=hwinit)

    duration_ms = file.duration_src
    if stop_time and duration_ms:
        hours, minutes, seconds = (float(part) for part in stop_time.split(":"))
        duration_ms = min(duration_ms, (hours * 3600 + minutes * 60 + seconds) * 1000)
    _run_ffmpeg(command, ui_manager, f"Encoding video for {file.title}", duration_ms)
    return outfile

def mkv_extract(infile, content, output_path, track_ids, track_names, ui_manager: UIManager):
    if len(track_ids) != len(track_names):
        raise PipelineError(f"Can't extract {content} from {infile.name}: "
                            f"got track ids {track_ids} but names {track_names}")
    command = [
        "mkvextract",
        infile.absolute(),
        content
    ]
    for i in range(0, len(track_ids)):
        command.append(str(track_ids[i]) + ":" + str((output_path / track_names[i]).absolute()))
        
    # print(command)
    
    _run_mkvtool(command, ui_manager, f"Extracting {content} from {infile.name}")

def import_image_subs(src, outfile, ui_manager: UIManager) -> Path:
    """Put a .sup or .idx file in a container, as MediaInfo can't read them."""
    _run_mkvtool(["mkvmerge", "--output", outfile.absolute(), src.absolute()], ui_manager, f"Reading {src.name}")
    return outfile

def extract_image_subs(src, track, outfile, has_video, ui_manager: UIManager) -> Path:
    """Copy a PGS or VobSub track to a file of its own, for encode_video to burn in."""
    # Time starts at the first stream that ffmpeg uses, which can move the first subtitle to 0.
    # When encoding that's the video, so read it here too. Files without one are already right.
    timing, video = ([], ["-map", "0:v:0", "-c", "copy", "-f", "null", "-"]) if has_video else (["-copyts"], [])
    command = _ffmpeg_command(src, [*video, "-map", f"0:s:{track}", "-c:s", "copy", "-f", "matroska"], outfile,
                              global_args=timing)
    _run_ffmpeg(command, ui_manager, f"Extracting image subtitles to {outfile.name}")
    return outfile

def extract_sub_track(src, track, out_path, filename, ui_manager: UIManager, convert_to_srt=True, sub_format=None):
    if src.suffix.lower() == ".srt":
        return src
    fmt = (sub_format or "").lower()
    # Timed Text / tx3g isn't a usable sidecar, always convert
    if convert_to_srt or fmt in ("timed text", "tx3g"):
        filename = filename + ".srt"
        codec = "srt"
    else:
        if fmt in ("utf-8", "srt"):
            fmt = "srt"
        filename = filename + "." + (fmt if fmt else "sub")
        codec = "copy"
    outfile = out_path / filename
    command = _ffmpeg_command(src, [
        "-map", "0:s:" + str(track),
        "-c:s", codec,
    ], outfile)
    _run_ffmpeg(command, ui_manager, f"Extracting {fmt or 'unknown'} subtitles to {outfile.name}")
    return outfile

def mux_mkv(file, out_path, ui_manager: UIManager, hardsub=False) -> Path:
    outfile = out_path / file.output_filename
    
    #aud_track = file.audio_info.audio_tracks[file.aud_track].streamorder
    # aud_track = file.audio_info.audio_tracks[file.aud_track].stream_identifier
    vid_track = str(file.get_vid_tracknum_absolute())
    aud_track = str(file.get_aud_tracknum_absolute())
    if os.name == "nt":
        lang = "en"
    else:
        lang = "en_US"
    sync = _audio_sync(file, ui_manager)
    if sync:
        print(f"Moving the audio by {sync} ms to keep it in sync")
    command = [
        "mkvmerge",
        "--ui-language", lang,
        "--output", str(outfile),
        # Segment Info Title is not a tag. Without an explicit --title,
        # mkvmerge copies it from the first input that has one (encoded
        # MKV, ASS Script Info, MP4 ©nam, etc.).
        "--title", "",
        "--video-tracks", vid_track,
        "--no-track-tags", "--no-global-tags",
        "--track-name", "0:",
        "--default-track-flag", "0",
        "--no-audio", "--no-subtitles",  "--no-attachments",
        "--language", "0:und",
        "(", file.vid_enc.absolute(), ")", # video track
        "--audio-tracks", aud_track,
        "--no-track-tags", "--no-global-tags",
        "--track-name", f"{aud_track}:",
        "--default-track-flag", aud_track,
        "--no-video", "--no-subtitles", "--no-chapters", "--no-attachments",
        *(["--sync", f"{aud_track}:{sync}"] if sync else []),
        "--language", f"{aud_track}:{file.aud_lang}", # audio track
        "(", file.aud_enc.absolute(), ")",
    ]
    
    track_order = ["--track-order", f"0:0,1:{aud_track}"]
    # Include the sub track, unless that's what we burned in.
    # Files without any subtitles have no sub_enc at all.
    if file.sub_enc and (not hardsub or file.hardsub_enc):
        sub_track = str(file.get_sub_tracknum_absolute())
        command = command + ["--no-video", "--no-audio", "--no-chapters", "--no-track-tags", "--no-global-tags","--no-attachments"]
        command = command + ["--subtitle-tracks", sub_track]
        command = command + ["--language", f"{sub_track}:{file.sub_lang}"]
        command = command + ["--track-name", f"{sub_track}:"]
        command = command + ["--default-track-flag", sub_track]
        command = command + ["(", file.sub_enc.absolute(), ")"]
        track_order[1] = track_order[1] + f",2:{sub_track}"
    
    # Append the track orders
    command = command + track_order
    
    # Debug
    # print(command)
    
    _run_mkvtool(command, ui_manager, f"Muxing {outfile.name}")
    return outfile