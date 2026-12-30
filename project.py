import math
import os
import re
import pickle
from pymediainfo import MediaInfo

from pathlib import Path

import numpy
from scipy.optimize import root_scalar

from enum import Enum

import constants
from commands import *
from errors import PipelineError
from media_file import MediaFile, NO_SUBS, is_image_sub
from models import Model,ModelType


# Everything we write to the workspace, numbered by MediaFile.number
WORKSPACE_FILES = re.compile(r"(vid|aud|sub|hsub|subsrc|hardsubsrc|start)\d+\.\w+")


class Project:
    class state(Enum):
        # Saved projects store these numbers, so don't change or reuse them
        NEW = 1
        AUDIO = 3
        SUBS = 4
        PROFILE = 5
        PROCESSING = 6
        DONE = 7

    def __init__(self, name="project", ui_manager=None):
        self.name = name
        # The YAML this was started with, so that project_loader can tell if it changed
        self.config = None
        self.ui = ui_manager
        self.project_state = self.state.NEW 
        self.workdir = None
        self.outputdir = None
        
        # One Model per video source, fitted to its CRF -> bitrate curve by
        # profile_crf_curve. MediaFile.source is an index into this
        self.sources = []

        self.files = []
        self.total_duration = 0
        self.total_audio_size = 0
        self.total_project_size = 0
        
        # self.profile = constants.BDP_S3700
        self.profile = constants.UBP_X700
        self.TARGET_SIZE = constants.BD_SIZE
        
        # Project options
        self.hardsub_all = False
        self.encode_aud = False
        self.hdr = None # None leaves it to the profile, see keeps_hdr
        self.fonts_dir = False
        self.cropstring = None
        self.scalestring = None
        self.videotune = None
        self.two_pass = False # nvenc multipass in bitrate mode; current_crf/last_attempted_crf hold bps

        # Project state variables
        self.current_crf = None
        self.last_attempted_crf = None
        self.files_to_process = None
        self.last_percent_off = None
        self.num_iterations = 0
        self.crf_hint = None # where to start instead of profiling, see process_project
        self.passes_this_run = 0 # counts towards constants.MAX_PASSES
        
        # The fine-tune model, fitted to our full passes
        self.fine_tune_model = Model(ModelType.EXPONENTIAL, maxsize=4)

        # Size-error history (fractional percent_off per encode pass).
        # Persisted across pause/resume so the UI History bar survives reloads.
        self.size_history = []

        # percent_off of every crf we've run a full pass at, so the search never
        # goes back over ground it has already covered
        self.crf_results = {}

    # Pickle stuff
    def __reduce__(self):
        # Return a tuple of the callable and the arguments to recreate the object
        # Exclude 'ui' from pickled state - it gets re-injected on load
        state = {k: v for k, v in self.__dict__.items() if k != 'ui'}
        return (self.__class__, (), state)

    def __setstate__(self, state):
        # Restore the instance's state from the state dictionary
        self.__dict__.update(state)

    @classmethod
    def load_or_build(cls, filename, ui_manager=None):
        pickle_file = f"{filename}.pkl"
        # Load the class from a file
        if os.path.exists(pickle_file):
            msg = f"Loading project from {pickle_file}"
            print(msg)
            with open(pickle_file, "rb") as f:
                instance = pickle.load(f)
            # Inject the UI manager into loaded instance
            instance.ui = ui_manager
            # Replay persisted size-error history into the UI's History bar.
            if ui_manager is not None:
                ui_manager.set_history(instance.size_history)
            return instance
        else:
            msg = f"{pickle_file} wasn't found, creating a new project"
            print(msg)
            return cls(filename, ui_manager=ui_manager)
        
    def save(self):
        print("Saving project to file")
        # Write to the side and swap it in, so being interrupted mid-save can't
        # corrupt the existing project file
        tmp_file = f"{self.name}.tmp.pkl"
        with open(tmp_file, "wb") as f:
            pickle.dump(self, f)
        os.replace(tmp_file, f"{self.name}.pkl")
            
    @staticmethod
    def _ensure_dir(path, label) -> Path:
        path = Path(path)
        if not path.exists():
            print(f"Defined {label} directory doesn't exist. Creating...")
            path.mkdir(parents=True)
        return path

    def set_work_dir(self, workdir):
        self.workdir = self._ensure_dir(workdir, "workspace")

    def set_output_dir(self, outdir):
        self.outputdir = self._ensure_dir(outdir, "output")

    def set_fonts_dir(self, fontdir):
        # font dir cannot be the same as workdir due to an ffmpeg interaction
        if Path(fontdir) == self.workdir:
            raise PipelineError("Fonts directory and workspace directory cannot be identical")
        self.fonts_dir = self._ensure_dir(fontdir, "fonts")

    def keeps_hdr(self, file: MediaFile) -> bool:
        """Should `file` stay HDR, if its source is? The file's own setting goes first,
        then the project's, then the profile's."""
        return next(hdr for hdr in (file.hdr, self.hdr, bool(self.profile.hdr_formats)) if hdr is not None)

    def burns_in_subs(self, file: MediaFile) -> bool:
        """Should `file` get its sub_track burned in, instead of included as a track? The
        file's own setting goes first, then the project's."""
        return self.hardsub_all if file.hardsub is None else file.hardsub

    # The money, we'll bisect our crf taking into account the percentage from various sources  
    def calc_target_crf(self):
        runtimes = [0] * len(self.sources) # in ms
        for file in self.files:
            runtimes[file.source] += file.duration_src

        def video_sizes(crf):
            """Estimated bytes of video from each source."""
            return [model.bitrate_given_crf(crf) / 8 * runtime / 1000
                    for model, runtime in zip(self.sources, runtimes)]

        def weighted_crf(crf):
            return sum(video_sizes(crf)) + self.total_audio_size - self.TARGET_SIZE

        botrange = constants.CRF_MIN
        toprange = 40
        # bisect needs the target to fall inside the range, so handle being off either end
        if weighted_crf(botrange) <= 0:
            print(f"Even crf {botrange} is estimated to fit the disc, starting from there")
            return self._snap_crf(botrange)
        if weighted_crf(toprange) >= 0:
            print(f"Even crf {toprange} isn't estimated to fit the disc, starting from there")
            return self._snap_crf(toprange)

        result = root_scalar(weighted_crf, method="bisect", bracket=[botrange, toprange])
        
        if result.converged:
            print(f"found a valid crf value of {result.root:.6f}")
            print("Estimated video per source:")
            for i, size in enumerate(video_sizes(result.root)):
                if size: # source numbers can be skipped
                    print(f"Source {i + 1}: {self.sources[i].bitrate_given_crf(result.root)/1000:.3f}kbps, "
                          f"{size/1000:.3f}kB or {size / self.TARGET_SIZE * 100:.3f}% of the total disc capacity")
            print("(should be less than 100 due to audio/sub stream sizes)")
        else:
            raise PipelineError("Could not converge on a starting crf")

        return self._snap_crf(result.root)

    def _snap_crf(self, crf):
        """Snap a CRF/CQ to whatever precision the configured encoder can
        actually act on.

        hevc_nvenc's CQ is 8.8 fixed-point but the driver only honours the top
        2 bits of the fractional byte (see constants.NVENC_CQ_STEP), so any
        finer value silently rounds. We ceil to the next quantum (higher CQ
        -> lower bitrate -> smaller file) so rounding bias pushes us toward
        the undersized side of the size target. Keeps every downstream
        consumer — the encoder, last_attempted_crf, and fine_tune_model data
        points — in agreement about what CRF actually ran.

        Also keeps the value within what the encoders accept, so a bad estimate
        can't run away.
        """
        crf = min(max(crf, constants.CRF_MIN), constants.CRF_MAX)
        if self.profile.video_codec == "hevc_nvenc":
            q = constants.NVENC_CQ_STEP
            return math.ceil(crf / q) * q
        return crf

    def _bracket_crf(self, crf):
        """Hold a proposed crf between the ones we already know are too big and
        the ones we know fit, so the search always narrows and can't bounce
        between the same few values. Returns the lowest crf known to fit once
        there is nothing better left to try.
        """
        # The highest crf that was oversized, and the lowest above it that fit
        too_big = max((c for c, off in self.crf_results.items() if off > 0), default=None)
        fits = min((c for c, off in self.crf_results.items()
                    if off <= 0 and (too_big is None or c > too_big)), default=None)

        if too_big is None:
            return crf if crf < fits else self._snap_crf(fits - constants.NVENC_CQ_STEP)
        if fits is None:
            return crf if crf > too_big else self._snap_crf(too_big + constants.NVENC_CQ_STEP)
        if too_big < crf < fits:
            return crf
        # Split the difference. This rounds up to `fits` once there's nothing left between
        crf = self._snap_crf((too_big + fits) / 2)
        if crf != self.last_attempted_crf:
            print(f"CRF {too_big} was oversized and {fits} fits, trying {crf}")
        return crf

    def _rate_str(self, crf):
        return f"{crf/1e6:.2f} Mbps" if self.two_pass else f"CRF {crf:.2f}"

    def add_file(self, file: MediaFile):
        """Register an already-built MediaFile with this project.

        Callers (e.g. project_loader) construct the MediaFile directly so we
        don't have to mirror MediaFile.__init__'s signature here. This method
        only handles project-level concerns: numbering, making room for its source,
        and applying project-wide encode-passthrough flags.
        """
        file.number = len(self.files) + 1

        while len(self.sources) <= file.source:
            self.sources.append(Model(ModelType.EXPONENTIAL))

        # If we don't have to burn in the subs we can save the passed src as the final data to be muxxed.
        # Audio isn't handled here as process_audio has to check its codec first.
        if not self.burns_in_subs(file):
            file.sub_enc = file.sub_src

        self.files.append(file)
        print(f"Added {file.title}: {file.vid_src}")
        print(f"From source: {file.source + 1}")
        
    def _record_size_history(self, percent_off):
        """Append a size-error data point and mirror it to the UI's History bar.
        Keeps the persisted list and the live display in sync from one call site.
        """
        self.size_history.append(percent_off)
        if self.ui is not None:
            self.ui.append_history(percent_off)

    def _resolve_stream(self, file: MediaFile, label, src, info):
        """Work out which file one of a file's streams comes from.

        Returns (src, MediaInfo), falling back to the video file when the stream
        doesn't have a file of its own.
        """
        if not src or src == file.vid_src:
            print(f"{label.capitalize()} source is the same as video")
            return file.vid_src, file.media_info
        if not info:
            print(f"Parsing separate {label} source {src}")
            # VobSub comes as two files, and the .idx is the one to open
            if src.suffix.lower() == ".sub" and src.with_suffix(".idx").exists():
                src = src.with_suffix(".idx")
            if src.suffix.lower() in (".sup", ".idx"):
                src = import_image_subs(src, self.workdir / f"{label}src{file.number}.mks", self.ui)
            info = MediaInfo.parse(src)
        return src, info

    def _choose_subtitles(self):
        """Settle on the sub_track of every file, which is None for the ones without subtitles."""
        images = []
        for file in self.files:
            tracks = file.sub_info.text_tracks
            if file.sub_track == NO_SUBS or not tracks:
                file.sub_track = None
            elif self.burns_in_subs(file):
                file.sub_track = file.sub_track or 0
            else:
                asked_for = file.sub_track is not None or file.sub_src != file.vid_src
                if file.sub_track is None:
                    file.sub_track = next((i for i, track in enumerate(tracks) if not is_image_sub(track)), None)
                    if file.sub_track is None and asked_for:
                        file.sub_track = 0
                    elif file.sub_track is None:
                        print(f"{file.title} only has image subtitles, leaving them out")
                if file.sub_track is not None and file.sub_track < len(tracks) and is_image_sub(tracks[file.sub_track]):
                    images.append(f"{file.title}: track {file.sub_track} of {file.sub_src} is {tracks[file.sub_track].format}")
        if images:
            raise PipelineError("\n".join([
                "Image subtitles (PGS and VobSub) can only be burned into the video. Set 'hardsub: true' on "
                "these files in the YAML to do that, or set 'sub_track' to a text track or to none:",
                *(f"  - {i}" for i in images)]))

    def _check_track_numbers(self):
        """Raise a PipelineError listing every track option that asks for a track its
        file doesn't have."""
        problems = []
        for file in self.files:
            wanted = [("aud_track", file.aud_track, file.audio_info.audio_tracks, "audio", file.aud_src)]
            # Burning in an .srt uses the whole file,
            # so the track number doesn't matter there
            if file.sub_track is not None and not (self.burns_in_subs(file) and file.sub_src.suffix.lower() == ".srt"):
                wanted.append(("sub_track", file.sub_track, file.sub_info.text_tracks, "subtitle", file.sub_src))
            if file.hardsub_src and not self.burns_in_subs(file) and file.hardsub_src.suffix.lower() != ".srt":
                wanted.append(("hardsub_track", file.hardsub_track, file.hardsub_info.text_tracks, "subtitle", file.hardsub_src))
            problems += [f"{file.title}: {option} is {track}, but {src} has {len(tracks)} {kind} track(s)"
                         for option, track, tracks, kind, src in wanted if track >= len(tracks)]
        if problems:
            raise PipelineError("\n".join(["Some tracks don't exist (they're counted from 0):",
                                           *(f"  - {p}" for p in problems)]))

    def _set_languages(self):
        """Copy the languages of the source tracks, before encoding or extracting them
        loses their tags."""
        unknown = []
        for file in self.files:
            file.aud_lang = file.aud_lang or file.audio_info.audio_tracks[file.aud_track].language
            if not file.aud_lang:
                unknown.append(f"{file.title}: audio track {file.aud_track} of {file.aud_src}")
            if file.sub_track is not None and not self.burns_in_subs(file):
                file.sub_lang = file.sub_lang or file.sub_info.text_tracks[file.sub_track].language or "und"
        if unknown:
            raise PipelineError("\n".join([
                "The language of some audio tracks is unknown. Set 'aud_lang' on these files in the YAML (such as "
                "'aud_lang: \"eng\"'), or add a language tag to the audio track itself:",
                *(f"  - {u}" for u in unknown)]))

    def _find_audio_offsets(self):
        for file in self.files:
            file.aud_offset = read_audio_offset(file, self.workdir, self.ui)
            offset = round(file.aud_offset or 0)
            if abs(offset) >= MIN_AUDIO_OFFSET:
                print(f"{file.title}: the audio starts {abs(offset)} ms {'after' if offset > 0 else 'before'} "
                      "the video, recorded the offset to keep them in sync")

    def scan_files(self):
        #self.total_duration = 0
        # Loop through the files and gather MediaInfo
        for file in self.files:
            if file.scanned and file.media_info:
                print("Media Info already scanned")
                continue
            print("Unscanned file detected")
            print(f"Parsing vid source {file.vid_src}")
            file.media_info = MediaInfo.parse(file.vid_src)
            # print(file.media_info.to_json())
            file.aud_src, file.audio_info = self._resolve_stream(file, "audio", file.aud_src, file.audio_info)
            file.sub_src, file.sub_info = self._resolve_stream(file, "sub", file.sub_src, file.sub_info)
            # Either hardsub option on its own is enough to ask for a hardsub
            if file.hardsub_src or file.hardsub_track is not None:
                file.hardsub_src, file.hardsub_info = self._resolve_stream(file, "hardsub", file.hardsub_src, file.hardsub_info)
                if file.hardsub_track is None:
                    file.hardsub_track = 0

            if file.media_info:
                file.duration_src = float(file.media_info.video_tracks[0].duration)
                #self.total_duration += file.duration_src
                file.scanned = True
                print(f"Scanned file of duration: {file.duration_src}ms")
                #print(file.media_info.to_data())
                
            # Mark up extra flags, like interlacing and framerate
            video_info = file.media_info.video_tracks[0]
            file.resolution = (video_info.width, video_info.height)
            # Plain HLG doesn't have an HDR format, and neither does PQ without details about the screen it was
            # made on. This can list more than one, such as "HLG / BT.2020 (10-bit)"
            transfer = video_info.transfer_characteristics or ""
            if video_info.hdr_format is not None or "PQ" in transfer or "HLG" in transfer:
                print(f"Detected an HDR file: {video_info.hdr_format or transfer}")
                file.source_hdr = True
                file.source_hlg = "HLG" in transfer
            if video_info.scan_type and (video_info.scan_type == "Interlaced"):
                print("This video source is interlaced, adding tag")
                file.interlaced = True
            if video_info.framerate_num and video_info.framerate_den:
                print("Detected frame rate attribute, setting")
                file.framerate = video_info.framerate_num + "/" + video_info.framerate_den
                
                
        print("Scanned all files")
        self._choose_subtitles()
        self._check_track_numbers()
        self._set_languages()
        self._find_audio_offsets()

        self._check_hdr_formats()
        
        # Go through and accumulate the duration
        self.total_duration = 0
        for file in self.files:
            self.total_duration += file.duration_src
            
        print(f"Calculated total duration of {self.total_duration/1000} seconds")
        print(f"or {self.total_duration/1000 / 60 / 60:.3f} hours")
        
        # Print some basic information about the project we're about to begin
        proj_kbps = (self.TARGET_SIZE * 8) / (self.total_duration/1000) / 1000
        
        print(f"Calculated a required file bitrate of {proj_kbps:.3f}Kb/s, that's audio and video")
        if proj_kbps <= 1000:
            print("Such a low bitrate per second required this essentially impossible, split to more disks")
        elif proj_kbps <= 5000:
            print("Low bitrate required to hit size requirements, if active 4k video, this will likely be insufficient.")
        elif proj_kbps >= 20000:
            print("We have so much overhead for bitrate here, it is likely more efficient to do a 2-pass encode instead.")
            if self.profile.video_codec == "hevc_nvenc":
                self.two_pass = self.ui.ask("Use 2-pass encoding? [y/N] ").strip().lower() == "y"
                print(f"2-pass encoding {'enabled' if self.two_pass else 'disabled'}")
                return
        self.ui.ask("press enter to confirm...")

    def extract_subs_and_fonts(self):
        for file in self.files:
            if file.subs_extracted:
                print(f"{file.title}'s subs and fonts have already been extracted")
                continue
            self.ui.update_task("Subs", file.number, len(self.files))
            has_subs = file.sub_track is not None and bool(file.sub_info.text_tracks)
            if not has_subs:
                print(f"{file.title} has no subtitles to include")
                file.sub_enc = None

            # Extract the attachments (fonts) from whichever file we're burning in subs from
            if self.burns_in_subs(file):
                font_src, font_info = file.sub_src, file.sub_info
            else:
                font_src, font_info = file.hardsub_src, file.hardsub_info
            if (font_src and font_src.suffix.lower() == ".mkv"
                    and font_info.tracks[0].attachments):
                attachments = font_info.tracks[0].attachments

                subnames = []
                delim = " / "
                if delim not in attachments:
                    subnames = [attachments]
                else:
                    subnames = attachments.split(delim)
                if not subnames:
                    print(f"{file.title} does not have subtitle attachments")
                else:
                    mkv_extract(font_src, "attachments", self.fonts_dir, list(range(1,len(subnames)+1)), subnames,
                                ui_manager=self.ui)
            def _extract_sub(src, info, track, name, convert_to_srt):
                t = info.text_tracks[track]
                if is_image_sub(t):
                    return extract_image_subs(src, track, self.workdir / f"{name}{file.number}{IMAGE_SUBS_SUFFIX}",
                                              bool(info.video_tracks), self.ui)
                fmt = (t.format or t.codec_id or "").lower()
                return extract_sub_track(src, track, self.workdir, name + str(file.number),
                                         self.ui, convert_to_srt=convert_to_srt, sub_format=fmt)

            # Extract a sidecar for the ffmpeg hardsub filter (keep ASS/etc, convert Timed Text)
            if self.burns_in_subs(file):
                if has_subs:
                    if file.sub_src.suffix.lower() != ".srt":
                        file.sub_enc = _extract_sub(file.sub_src, file.sub_info, file.sub_track, "sub", False)
                    else:
                        file.sub_enc = file.sub_src
                    file.sub_track = 0
            elif file.hardsub_src:
                if file.hardsub_src.suffix.lower() != ".srt":
                    file.hardsub_src = _extract_sub(file.hardsub_src, file.hardsub_info, file.hardsub_track, "hsub", False)
                    file.hardsub_track = 0
                file.hardsub_enc = file.hardsub_src
                print(f"Final hardsub source configured")

            # Mux-bound track: extract/convert only when needed; keep
            # SubRip-compatible text tracks directly from the source container.
            if has_subs and not self.burns_in_subs(file):
                sub_track_info = file.sub_info.text_tracks[file.sub_track]
                sub_fmt = (sub_track_info.format or "").lower()
                sub_codec_id = (sub_track_info.codec_id or "").lower()
                # If it's already plain SubRip-compatible text (SRT/UTF-8),
                # don't extract/re-encode a second copy; let mkvmerge pick
                # the subtitle stream directly from the original container.
                if (
                    sub_fmt in ("subrip", "srt", "utf-8")
                    or sub_codec_id in ("s_text/utf8", "srt")
                ):
                    print(
                        f"Subtitle track {file.sub_track} is already SubRip-compatible "
                        f"({sub_fmt or sub_codec_id}), keeping original stream for muxing"
                    )
                    file.sub_enc = file.sub_src
                else:
                    print(
                        f"Subtitle track {file.sub_track} is {sub_fmt or sub_codec_id or 'unknown'}, "
                        f"extracting/converting for muxing"
                    )
                    file.sub_enc = _extract_sub(
                        file.sub_src,
                        file.sub_info,
                        file.sub_track,
                        "sub",
                        True,
                    )
                    file.sub_track = 0
                    file.sub_info = MediaInfo.parse(file.sub_enc)
                    print(f"Final sub source configured")

            file.subs_extracted = True

        self.save()
            
        
    def _check_hdr_formats(self):
        """Stop if any file would be kept in a kind of HDR that the player can't show."""
        problems = []
        for file in self.files:
            if not file.source_hdr or not self.keeps_hdr(file):
                continue
            # This has its own colors and no HDR10 picture to fall back on
            if re.match(r"dv\w+\.05", file.media_info.video_tracks[0].hdr_format_profile or ""):
                problems.append(f"{file.vid_src}: Dolby Vision profile 5 would come out with the wrong colors")
            elif file.hdr_format not in self.profile.hdr_formats:
                supported = " and ".join(self.profile.hdr_formats) or "SDR"
                problems.append(f"{file.vid_src}: this is {file.hdr_format}, but the player only supports {supported}")
        if problems:
            # TODO: convert these to HDR10 instead of refusing them
            raise PipelineError("\n".join([
                "Can't keep these files in HDR. Set 'hdr: false' on them to convert them to SDR, or use a different source:",
                *(f"  - {p}" for p in problems)]))

    def _run_encode(self, file: MediaFile, crf, out_path, **clip) -> Path:
        """Encode a file's video with the project's settings.

        Everything that encodes video goes through here, so that profiling
        measures exactly what the real passes will run. `clip` can limit how much
        of the file is encoded, using encode_video's start_time/stop_time.
        """
        return encode_video(file,
                            out_path=out_path,
                            crf=crf,
                            profile=self.profile,
                            hardsub=self.burns_in_subs(file),
                            fontsdir=self.fonts_dir.absolute(),
                            cropstring=self.cropstring,
                            scalestring=self.scalestring,
                            videotune=self.videotune,
                            keephdr=self.keeps_hdr(file),
                            two_pass=self.two_pass,
                            ui_manager=self.ui,
                            **clip)

    def encode_vid(self, file: MediaFile, crf, force=False):
        if file.vid_enc and not force:
            print(f"Encoded video file found at {file.vid_enc}, skipping...")
            return
        print(f"Encoding video for {file.title}")
        self.ui.update_task("File", file.number, len(self.files))
        self.ui.update_status(f"Encoding video with {self._rate_str(crf)}")
        file.vid_enc = self._run_encode(file, crf, self.workdir)

        print(f"Saved encoded video to {file.vid_enc}")
        self.ui.update_file_progress(100.0)
        self.save()
        
    def finalize_file(self, file: MediaFile):
        self.ui.update_task("Mux", file.number, len(self.files))
        self.ui.update_status(f"Muxing {file.title}")
        file.final = mux_mkv(file, self.outputdir, ui_manager=self.ui, hardsub=self.burns_in_subs(file))
        print(f"Marked {file.title} as finalized")
        self.save()

    
    # Run this to build a baseline crf dataset for each of our sources
    # The defaults cover about 4 to 50 Mbps of 4k. The curve isn't quite the straight line (in log
    # bitrate) that we fit, so an even wider range makes the estimate worse in the middle
    def profile_crf_curve(self, range_lo=18, range_hi=32) -> None:
        # How many points to profile. Our model needs at least 3 to fit
        stepsize = 4
        # High crf to low crf to save time in case we're monitoring live
        crfs = numpy.linspace(range_hi, range_lo, stepsize)
        
        # fix up our crfs with our rounding function
        crfs[:] = [self._snap_crf(c) for c in crfs]
        
        workpath = self._ensure_dir("./profile", "profiling")

        # Each source gets its own curve, measured from its first file
        profile_files = {}
        for file in self.files:
            profile_files.setdefault(file.source, file)
        print(f"Need to profile {len(profile_files)} source(s)")

        point = 0
        for source, file in profile_files.items():
            model = self.sources[source]
            print(f"Profiling source {source + 1} using {file.title}")
            for crf in crfs:
                point += 1
            # while self.current_crf <= range_hi:
                if crf in model.crf_data:
                    print(f"We've previously profiled point {crf}, skipping")
                    continue
                print(f"Profiling video with crf: {crf}")
                self.ui.update_status(f"Profiling video with crf: {crf}")
                self.ui.update_task("Profile", point, len(profile_files) * len(crfs))
                result = self._run_encode(file, crf, workpath,
                            #start_time=300, # start after openings
                            stop_time="01:00:00")
                            #stop_time="00:05:00") # Low value for testing

                info = MediaInfo.parse(result)
                
                # Uncomment for some extra debug info if need be
                # print(info.video_tracks[0].to_data())
        
                bitrate = info.video_tracks[0].bit_rate
                
                if bitrate is None:
                    raise PipelineError(f"Couldn't read the bitrate of the profiling encode {result}")
                model.add_data_point(crf, bitrate)
                self.save()
                print(f"crf: {crf}\nbitrate: {bitrate}")
                # Delete our file to prepare for next loop iteration
                os.remove(result.absolute())
            
    @staticmethod
    def _audio_codec_name(track):
        """MediaInfo's name for an audio track's codec, except that it reports MP3
        as layer 3 of "MPEG Audio"."""
        if track.format == "MPEG Audio" and track.format_profile == "Layer 3":
            return "MP3"
        return track.format

    def process_audio(self):
        # First loop either encodes the audio or validates the codec
        for file in self.files:
            # print(file.media_info.audio_tracks[file.aud_track].to_data())
            if file.aud_enc:
                print("Encoded audio file found, skipping encode...")
                continue
            # Check our audio format and take the appropriate action
            track = file.audio_info.audio_tracks[file.aud_track]
            audformat = self._audio_codec_name(track)
            audformat_other = track.other_format[0]
            supported = audformat in self.profile.supported_audio_codecs
            if supported and not self.encode_aud:
                if audformat == "DTS" and audformat_other != "DTS":
                    print(f"Fancy DTS \"{audformat_other}\" detected, extracting elementary DTS")
                    self.ui.update_task("Audio", file.number, len(self.files))
                    self.ui.update_status(f"Extracting DTS for {file.title}")
                    file.aud_enc = extract_elementary_dts_audio(file,
                        out_path=self.workdir,
                        ui_manager=self.ui)
                    # Set the track to 0 for the new file
                    file.aud_track = 0
                    file.aud_start = 0
                    print(f"Saved DTS elementary stream to {file.aud_enc}")
                else:
                    print(f"Audio track of type {audformat} is valid, continuing")
                    file.aud_start = read_muxed_audio_start(file, self.workdir, self.ui)
                    if file.aud_start is None:
                        raise PipelineError(f"{file.title}: mkvmerge can't read audio track {file.aud_track} of {file.aud_src}, "
                                            "so the output would be silent. Set 'encode_aud: true' in the YAML to re-encode it, "
                                            "or remux the file to .mkv first")
            else:
                if supported:
                    print(f"{audformat} is supported, but we've been asked to encode the audio")
                else:
                    print(f"{audformat} isn't in the list of supported codecs, {self.profile.supported_audio_codecs}")
                print(f"Encoding the audio of {file.title}")
                self.ui.update_task("Audio", file.number, len(self.files))
                self.ui.update_status(f"Encoding audio for {file.title}")
                file.aud_enc = encode_audio(file,
                            out_path=self.workdir,
                            profile=self.profile,
                            ui_manager=self.ui)
                # Set the track to 0 for the new file
                file.aud_track = 0
                file.aud_start = 0
                print(f"Saved encoded audio to {file.aud_enc}")
            self.save()
                
        
        # Loop over again to tally the audio size
        print("Re-calculating total audio size")
        self.total_audio_size = 0
        for file in self.files:
            # get the audio bitrate and add it to cumulative
            # re-scan if we've modified the audio somehow
            if file.aud_enc is not None:
                print(f"Re-scanning the audio of {file.title}")
                file.audio_info = MediaInfo.parse(file.aud_enc)
            else:
                file.aud_enc = file.aud_src
            # print(file.aud_enc)
            # print(audio_info.audio_tracks[0].to_data())
            size = file.audio_info.audio_tracks[file.aud_track].stream_size
            if not size:
                print(f"MediaInfo doesn't know the size of {file.title}'s audio, measuring it")
                self.ui.update_task("Audio", file.number, len(self.files))
                self.ui.update_status(f"Measuring audio for {file.title}")
                size = measure_audio(file, self.ui)
            self.total_audio_size += size
        
        print(f"Processed all audio with a total stream size of {self.total_audio_size} bytes")
        print(f"or {(self.total_audio_size / self.TARGET_SIZE)*100:.3f}% of the disc")
    
    def check_size_threshhold(self, thresh=constants.THRESHHOLD):
        # Calculate the total size
        self.total_project_size = 0
        for file in self.files:
            if not file.final:
                raise PipelineError(f"{file.title} hasn't been finalized")
            self.total_project_size += MediaInfo.parse(file.final).tracks[0].file_size
        
        print(f"Total project size is {self.total_project_size} bytes")
        percent_off = (self.total_project_size - self.TARGET_SIZE) / self.TARGET_SIZE
        
        print(f"We are off by {percent_off*100}% and our goal is {thresh*100*-1}")
        return percent_off   
     
    def _threshhold(self) -> float:
        return constants.TWO_PASS_THRESHHOLD if self.two_pass else constants.THRESHHOLD

    def _on_target(self) -> bool:
        """Did the last pass land in the threshhold, on the undersized side?"""
        return -self._threshhold() < self.last_percent_off <= 0

    # Intended to be run again and again in the state machine until the project threshhold is reached    
    def approach_threshhold(self) -> bool:
        # TODO: probably change all this logic to a state machine so nothing falls through the gaps
        # Logic to calculate the new crf mid-project
        thresh = self._threshhold()
        # Video bytes we're aiming for in 2-pass mode (land mid-window, undersized)
        vid_aim = self.TARGET_SIZE * (1 - thresh / 2) - self.total_audio_size
        if not self.last_percent_off:
            print("Haven't completed the first run")
        elif self._on_target():
            print("We've hit our size threshhold")
            return True
        elif self.two_pass:
            # 2-pass VBR is near-linear in size, so scale the video bitrate proportionally
            vid_actual = self.total_project_size - self.total_audio_size
            self.current_crf = self.last_attempted_crf * vid_aim / vid_actual
            print(f"Off by {self.last_percent_off*100:.3f}%, rescaling video bitrate to {self.current_crf/1e6:.3f} Mbps")
        # If bigger crfs don't look smaller, don't bother
        elif self.fine_tune_model.r_squared and self.fine_tune_model.params[0] < 0:
            # If we've fitted our fine tuning function
            # PS, This is written knowing it's taking into account the total file bitrate and not just
            # the video stream, this is okay as the audio is small and we refit after every pass
            print("Using our fine-tuning function to approach the final threshhold")
            target_bitrate = (self.TARGET_SIZE * 8) / self.total_duration # we want this in bits/s
            # Subtract our aiming threshhold because we want to come in undersized
            target_bitrate_w_threshhold = target_bitrate * (1 - constants.THRESHHOLD_TARGET)
            self.current_crf = self.fine_tune_model.crf_given_bitrate(target_bitrate_w_threshhold)
            print(f"We're aiming for a bitrate between {target_bitrate_w_threshhold} and {target_bitrate} ({constants.THRESHHOLD * 100}% within target).\nOur fine tuning model estimates a crf of {self.current_crf}")
        else:
            print("We're going to use the naiive method to creep up on our target this pass")
            increment = .25  # 25% of our error
            if self.last_percent_off > 0:
                # If we're oversized we need a big jump to get undersized
                # double change to get us undersized
                print("We're oversized")
                # we don't want it taking forever to get to an undersized state, but
                # we also don't want to overshoot, so we limit the floor of the undersizing step
                percent_to_change = abs(self.last_percent_off) * increment
                percent_to_change = max(percent_to_change, .005) # .5% floor for now
                # Undersizing can never step more than this, so hold oversizing to the same
                percent_to_change = min(percent_to_change, increment)
                self.current_crf = self.last_attempted_crf * (1+percent_to_change)
                print(f"We were over by {self.last_percent_off*100}%, adjusting by {percent_to_change*100}%")
            elif self.last_percent_off < (constants.THRESHHOLD * -1):
                # If we're undersized
                print("We're undersized (good)")
                percent_to_change = abs(self.last_percent_off) * (increment)
                self.current_crf = self.last_attempted_crf * (1-percent_to_change)
                print(f"We were under by {self.last_percent_off*100}%, adjusting by {percent_to_change*100}%")            
        
        # We are starting new and haven't processed any files
        if not self.files_to_process:
            print("Starting our processing step fresh")
            self.files_to_process = self.files.copy()
            for file in self.files_to_process:
                file.reset()
            # Figure out what crf to use
            if self.two_pass and not self.last_attempted_crf:
                if self.crf_hint:
                    print("Ignoring crf hint, 2-pass mode uses a calculated bitrate")
                self.current_crf = vid_aim * 8 / (self.total_duration / 1000)
                print(f"First 2-pass attempt, targeting a video bitrate of {self.current_crf/1e6:.3f} Mbps")
            elif self.crf_hint and not self.last_attempted_crf :
                print(f"We got a hint on where to start, beginning with crf {self.crf_hint}")
                self.current_crf = self.crf_hint
            elif not self.last_attempted_crf:
                self.current_crf = self.calc_target_crf()
                print(f"First attempt at a pass, using our profiled curve to estimate a crf of {self.current_crf}")
        else:
            print(f"Resuming previously stopped processing with crf of {self.current_crf}")
        
            
        # Snap the newly-computed CRF to the encoder's real precision before
        # doing anything else with it — keeps the value we hand to the
        # encoder, store as last_attempted_crf, and feed to fine_tune_model
        # identical to what actually ran.
        if not self.two_pass:
            self.current_crf = self._snap_crf(self.current_crf)
            if self.crf_results:
                self.current_crf = self._bracket_crf(self.current_crf)
                # Only ever handed back the crf we just ran if nothing better is left to try
                if self.current_crf == self.last_attempted_crf:
                    if self.last_percent_off <= 0:
                        print(f"CRF {self.current_crf} is the best that fits (off by {self.last_percent_off*100:.2f}%). Accepting as final.")
                        return True
                    raise PipelineError(f"Still oversized at the maximum CRF of {self.current_crf}, this project can't fit the disc")

        # Checked here, as only now do we know that the last pass wasn't good enough
        if self.passes_this_run >= constants.MAX_PASSES:
            raise PipelineError(
                f"Still off by {self.last_percent_off*100:.2f}% after {self.passes_this_run} passes, stopping here. "
                "The last pass is in the output directory. Run the project again to keep trying.")

        print(f"Pass {self.num_iterations + 1}: encoding the project with {self._rate_str(self.current_crf)}, last attempted was {self.last_attempted_crf}")
        self.ui.update_pass(self.num_iterations + 1)
        self.encode_files(self.files_to_process, self.current_crf)
        self.last_attempted_crf = self.current_crf
        self.last_percent_off = self.check_size_threshhold(thresh)
        self._record_size_history(self.last_percent_off)
        if not self.two_pass:
            # check_size_threshhold sets self.total_project_size, we can use it to calculate the data for our fine-tuner
            project_bitrate = (self.total_project_size * 8) / self.total_duration # we want this in bits/s
            self.fine_tune_model.add_data_point(self.last_attempted_crf, project_bitrate)
            self.crf_results[self.last_attempted_crf] = self.last_percent_off
        return False
        # We're all set to loop another time

    # This is where we'll spawn a server and distribute work.
    # For now we just do it locally
    def encode_files(self, file_list, crf):
        total_files = len(self.files)
        current_idx = total_files - len(file_list) + 1

        # Add a new line here to print the current file index
        print(f"Processing file {current_idx} of {total_files}")

        while file_list:
            file = file_list[0] # get a ref to the first element

            # Update overall progress
            still_to_encode = sum(later.duration_src for later in file_list[1:] if not later.vid_enc)
            self.ui.update_overall_progress(current_idx-1, total_files, still_to_encode)
            self.ui.update_status(f"{self._rate_str(crf)} | Processing {file.title}")

            # We haven't encoded
            if not file.vid_enc:
                self.encode_vid(file, crf)
                self.save()
                file.final = None # We've re-encoded so we'll need to re-finalize
            if not file.final:
                self.finalize_file(file)
            # if everything went well, this is where we can remove the file from the list.
            # When resuming it may have already been finalized, it's still done with.
            file_list.pop(0)
            current_idx += 1
            self.save()
                

    def _clean_workspace(self):
        """Delete our intermediate files, and nothing else that might be in there."""
        # The output directory could be the same one
        outputs = [file.final.absolute() for file in self.files if file.final]
        for path in self.workdir.iterdir():
            if path.is_file() and WORKSPACE_FILES.fullmatch(path.name) and path.absolute() not in outputs:
                try:
                    path.unlink()
                except OSError as e: # such as being open in a video player
                    print(f"Couldn't delete {path}: {e.strerror}")
        print(f"Cleaned the workspace {self.workdir}")

    # The project state machine
    # TODO: Put more resume logic into here and out of approach_threshhold
    def process_project(self, crf_hint=None):
        if crf_hint is not None:
            # Remember it, as we skip the profiling that resuming without it would need
            self.crf_hint = crf_hint
            # A project that hasn't been scanned yet isn't saved, so its config can still be changed
            if self.project_state is not self.state.NEW:
                self.save()
        while self.project_state is not self.state.DONE:
            # The project hasn't been started
            if self.project_state is self.state.NEW:
                self.ui.update_status("Scanning media files...")
                # We need to scan the files to get our info
                try:
                    self.scan_files()
                except BaseException:
                    # This isn't saved, so the next run starts over and needs an empty workspace
                    self._clean_workspace()
                    raise
                self.project_state = self.state.AUDIO
                self.save()
                continue
            elif self.project_state is self.state.AUDIO:
                self.ui.update_status("Processing audio streams...")
                # Encode or verify our audio streams
                self.process_audio()
                self.project_state = self.state.SUBS
                self.save()
                continue
            elif self.project_state is self.state.SUBS:
                self.ui.update_status("Extracting subtitles and fonts...")
                # Process our subtitles
                self.extract_subs_and_fonts()
                self.project_state = self.state.PROFILE
                self.save()
                continue
            elif self.project_state is self.state.PROFILE:
                # profile our video if we haven't yet
                if self.two_pass:
                    print("2-pass mode, no need to profile")
                elif not self.crf_hint:
                    self.ui.update_status("Profiling CRF curve...")
                    self.profile_crf_curve()
                else:
                    print("We have a crf hint, no need to profile")
                self.project_state = self.state.PROCESSING
                self.save()
                continue
            elif self.project_state is self.state.PROCESSING:
                self.ui.update_status("Beginning video encoding...")
                self.passes_this_run = 0
                while (not self.approach_threshhold()):
                    self.num_iterations += 1
                    self.passes_this_run += 1
                    self.save()
                self.project_state = self.state.DONE
                self.save()
                self._clean_workspace()
                continue
            else:
                raise PipelineError(f"Don't know how to continue from project state {self.project_state}")

        print(f"Yay we're done after {self.num_iterations} tries")
        self.ui.update_status("Complete!")
        self.ui.update_file_progress(100.0)
        self.ui.update_overall_progress(len(self.files), len(self.files))