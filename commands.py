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
        result = run_tool(str_command, on_line or ui_manager.log, on_progress)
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
    be, leave it out to not move the episode's progress bar.
    """
    def show_progress(progress):
        ui_manager.update_encode_stats(progress, duration_ms)
        if duration_ms > 0:
            ui_manager.update_episode_progress(min(100.0, progress.position_ms / duration_ms * 100))

    if duration_ms > 0:
        ui_manager.update_episode_progress(0.0)
    try:
        _run(command, ui_manager, task, on_progress=show_progress)
    finally:
        ui_manager.update_encode_stats(None)

# "Progress: 47%", in whichever language MKVToolNix is using
MKVTOOL_PROGRESS = re.compile(r"\D*(\d{1,3})\s*%")

def _run_mkvtool(command, ui_manager: UIManager, task: str, show_progress=True) -> None:
    """Run an MKVToolNix command, which exit 1 for "finished, with warnings". Its
    progress moves the episode's progress bar, unless `show_progress` is off.
    """
    def show_line(line):
        match = MKVTOOL_PROGRESS.fullmatch(line)
        if not match:
            ui_manager.log(line)
        elif show_progress:
            ui_manager.update_episode_progress(float(match[1]))

    _run(command, ui_manager, task, on_line=show_line, warning_code=1)

def _escape_filter_path(path) -> str:
    """Escape a path for use as an option value inside an ffmpeg filtergraph.

    ffmpeg unescapes twice: once for the filter's option list, then once for
    the filtergraph itself. https://ffmpeg.org/ffmpeg-filters.html#Notes-on-filtergraph-escaping
    """
    option = re.sub(r"([\\':])", r"\\\1", path.absolute().as_posix())
    return re.sub(r"([\\'\[\],;])", r"\\\1", option)

def _safe_filename(name: str) -> str:
    """Replace characters that Windows doesn't allow in filenames."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)

def encode_audio(episode, out_path, profile, ui_manager: UIManager) -> Path:
    filename = "aud" + str(episode.ep_num) + ".mkv"
    
    command = _ffmpeg_command(episode.aud_src, [
        "-c:a", profile.audio_codec,
        #"-b:a", profile.audio_bitrate,
        "-q:a", profile.audio_qual,
        "-ac", "2",
        "-map", "a:" + str(episode.aud_track),
        "-map_metadata", "-1",
    ], out_path / filename)
    _run_ffmpeg(command, ui_manager, f"Encoding audio for episode {episode.ep_num}", episode.duration_src)
    # ffmpeg aac bug, stream size isn't correctly written to output file.
    # we need to run mkvpropedit to manually correct this.
    # This is safe to do blindly because the tool is included with mkvtoolsnix
    command = ["mkvpropedit",
               (out_path / filename).absolute(),
               "--add-track-statistics-tags"]
    # This follows straight after the encode, so leave the bar where it ended
    _run_mkvtool(command, ui_manager, f"Tagging audio for episode {episode.ep_num}", show_progress=False)
    return out_path / filename

def extract_elementary_dts_audio(episode, out_path, ui_manager: UIManager) -> Path:
    filename = "aud" + str(episode.ep_num) + ".dts"
    
    command = _ffmpeg_command(episode.aud_src, [
        "-map", "a:" + str(episode.aud_track),
        "-c:a", "copy",
        "-bsf:a", "dca_core",
    ], out_path / filename)
    _run_ffmpeg(command, ui_manager, f"Extracting DTS audio for episode {episode.ep_num}", episode.duration_src)
    return out_path / filename

# Everything describing an HDR picture that ffmpeg carries along with each frame
HDR_SIDE_DATA = ("MASTERING_DISPLAY_METADATA", "CONTENT_LIGHT_LEVEL", "DYNAMIC_HDR_PLUS", "DYNAMIC_HDR_VIVID",
                 "DOVI_RPU_BUFFER", "DOVI_METADATA", "AMBIENT_VIEWING_ENVIRONMENT")


# The encode settings deliberately have no defaults, so a caller can't leave one out unnoticed
def encode_video(episode, out_path, profile, crf, hardsub_all, fontsdir, ui_manager: UIManager, *,
                 cropstring, scalestring, videotune, keephdr, two_pass,
                 start_time=None, stop_time=None) -> Path:
  
    # TODO: for dolby vision this will need to be changed to ts or mp4 (depending on audio)
    outfile = out_path / ("vid" + str(episode.ep_num) + ".mkv")
    use_nvenc = profile.video_codec == "hevc_nvenc"
    tonemap = episode.hdr and not keephdr

    # build the level-setting string based on the encoder chosen
    if profile.video_codec == "libx264" or \
       profile.video_codec == "hevc_nvenc":
        level = ["-level", profile.video_level]
    elif profile.video_codec == "libx265":
        # TODO: these levels are hardcoded for 5.1, put some logic in to adjust accordingly
        level = ["-x265-params", f"level-idc={profile.video_level}:vbv-bufsize=160000:vbv-maxrate=160000"]
        if keephdr:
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
                         "-lookahead_level", "auto"]
        else:
            # NVENC -cq is 8.8 fixed-point but the driver only honors the top 2 bits
            # of the fractional byte (see constants.NVENC_CQ_STEP). Quantize here so
            # every caller passes a value the encoder can actually act on.
            crf = round(crf / constants.NVENC_CQ_STEP) * constants.NVENC_CQ_STEP
            rate_args = ["-cq", str(crf),
                         "-tune", "uhq",
                         "-bufsize", "160M",
                         "-tier", "high",
                         "-lookahead_level", "3"]
        encoder_args = [
            # "-pix_fmt", profile.pixel_format,
            *level,
            "-rc", "vbr",
            *rate_args,
            "-preset", "p7",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
            "-b_ref_mode", "2",
            "-profile:v", "main10",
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

    # nvenc only needs the vulkan device when libplacebo has to upload to it (HDR -> SDR below)
    hwinit = ["-init_hw_device", gpustring] if tonemap or not use_nvenc else []

    filters = []
    if episode.interlaced:
        print("Interlaced episode detected, deinterlacing")
        filters.append("yadif=mode=0:parity=-1:deint=all")

    if cropstring:
        print(f"Cropstring detected: {cropstring}")
        filters.append(f"crop={cropstring}")

    if scalestring:
        print(f"Scalestring detected: {scalestring}")
        filters.append(f"scale={scalestring}")

    if ((hardsub_all and episode.sub_enc) or 
        episode.hardsub_enc):
        if hardsub_all:
            print("Adding global hardsub")
            sub_source = episode.sub_enc
        else:
            print("Adding local hardsub")
            sub_source = episode.hardsub_enc
        subpath = _escape_filter_path(sub_source)
        fontpath = _escape_filter_path(fontsdir)
        filters.append(f"subtitles=filename={subpath}:fontsdir={fontpath}")

    if tonemap:
        print("HDR detected, using libplacebo to convert to SDR")
        filters += ["hwupload",
                    f"libplacebo=tonemapping=auto:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=limited:deband=true:gamut_mode=desaturate:format={profile.pixel_format}",
                    "hwdownload",
                    f"format={profile.pixel_format}"]
        # The encoder would write these to our SDR file. libplacebo reads them, so this goes last
        filters += [f"sidedata=mode=delete:type={type}" for type in HDR_SIDE_DATA]
    elif episode.hdr:
        print("HDR source detected and our target video will also be hdr")

    filter_args = ["-vf", ",".join(filters)] if filters else []

    # Options that only apply to some episodes or projects
    extra_args = []

    # Add the rate if it's specificed in the episode
    if episode.framerate:
        print("adding framerate " + episode.framerate)
        extra_args += ["-r", episode.framerate]

    # Add a start time if specified
    if start_time and episode.duration_src:
        print(f"adding a start time of {start_time}")
        extra_args += ["-ss", str(start_time)]

    # Add a stop time if our video duration exceeds what is specified
    if stop_time and episode.duration_src:
        print("adding a stop time of " + stop_time)
        extra_args += ["-t", stop_time]

    # Add a video tune option if provided
    if videotune:
        print(f"adding a video tune option of '{videotune}'")
        extra_args += ["-tune", videotune]

    # Add option to allow our mp4 to be hdr/dv compliant
    if keephdr:
        print(f"enabling '-strict unofficial' to keep hdr")
        extra_args += ["-strict", "unofficial"]

    command = _ffmpeg_command(episode.vid_src, [
        "-c:v", profile.video_codec,
        *encoder_args,
        "-map", "v:" + str(episode.vid_track),
        *filter_args,
        "-map_metadata", "-1",
        *extra_args,
    ], outfile, global_args=hwinit)

    duration_ms = episode.duration_src
    if stop_time and duration_ms:
        hours, minutes, seconds = (float(part) for part in stop_time.split(":"))
        duration_ms = min(duration_ms, (hours * 3600 + minutes * 60 + seconds) * 1000)
    _run_ffmpeg(command, ui_manager, f"Encoding video for episode {episode.ep_num}", duration_ms)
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

def extract_sub_track(src, track, out_path, filename, ui_manager: UIManager, convert_to_srt=True, sub_format=None):
    if src.suffix.lower() == ".srt":
        return src
    fmt = (sub_format or "").lower()
    if fmt in ("pgs", "vobsub", "hdmv"):
        raise PipelineError(f"Can't convert bitmap subtitles ({fmt}) in {src.name} to SRT, pick a text track instead")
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

def mux_mkv(episode, out_path, ui_manager: UIManager, hardsub_global=False) -> Path:
    # We want 2 digts for our episode number string unless we need more
    if episode.ep_num <= 99:
        ep_num_str = "{:02d}".format(int(episode.ep_num))
    else:
        ep_num_str = str(episode.ep_num)
    outfile = out_path / (ep_num_str + " - " + _safe_filename(episode.ep_name) + ".mkv")
    
    #aud_track = episode.audio_info.audio_tracks[episode.aud_track].streamorder
    # aud_track = episode.audio_info.audio_tracks[episode.aud_track].stream_identifier
    vid_track = str(episode.get_vid_tracknum_absolute())
    aud_track = str(episode.get_aud_tracknum_absolute())
    if os.name == "nt":
        lang = "en"
    else:
        lang = "en_US"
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
        "(", episode.vid_enc.absolute(), ")", # video track
        "--audio-tracks", aud_track,
        "--no-track-tags", "--no-global-tags",
        "--track-name", f"{aud_track}:",
        "--default-track-flag", aud_track,
        "--no-video", "--no-subtitles", "--no-chapters", "--no-attachments",
        "--language", f"{aud_track}:eng", # audio track
        "(", episode.aud_enc.absolute(), ")",
    ]
    
    track_order = ["--track-order", f"0:0,1:{aud_track}"]
    # If we aren't hardsubbing the episode (either project-wide via
    # hardsub_global or per-episode via hardsub_enc), include the sub track.
    # Episodes without any subtitles have no sub_enc at all.
    if episode.sub_enc and (not hardsub_global or episode.hardsub_enc):
        sub_track = str(episode.get_sub_tracknum_absolute())
        command = command + ["--no-video", "--no-audio", "--no-chapters", "--no-track-tags", "--no-global-tags","--no-attachments"]
        command = command + ["--subtitle-tracks", sub_track]
        command = command + ["--language", f"{sub_track}:eng"]
        command = command + ["--track-name", f"{sub_track}:"]
        command = command + ["--default-track-flag", sub_track]
        command = command + ["(", episode.sub_enc.absolute(), ")"]
        track_order[1] = track_order[1] + f",2:{sub_track}"
    
    # Append the track orders
    command = command + track_order
    
    # Debug
    # print(command)
    
    _run_mkvtool(command, ui_manager, f"Muxing {outfile.name}")
    return outfile