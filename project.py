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
from episode import Episode
from errors import PipelineError
from models import Model,ModelType
from source import Source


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
        self.ui = ui_manager
        self.project_state = self.state.NEW 
        self.workdir = None
        self.outputdir = None
        
        self.sources = []
        
        self.episodes = []
        self.total_duration = 0
        self.total_audio_size = 0
        self.total_project_size = 0
        
        # self.profile = constants.BDP_S3700
        self.profile = constants.UBP_X700
        self.TARGET_SIZE = constants.BD_SIZE
        
        # Project options
        self.hardsub_all = False
        self.encode_aud = False
        self.hdr = False
        self.fonts_dir = False
        self.cropstring = None
        self.scalestring = None
        self.videotune = None
        self.two_pass = False # nvenc multipass in bitrate mode; current_crf/last_attempted_crf hold bps

        # Project state variables
        self.current_crf = None
        self.last_attempted_crf = None
        self.eps_to_process = None
        self.last_percent_off = None
        self.num_iterations = 0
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

    def add_source(self, name=None):
        for s in self.sources:
            if s.name == name:
                print("source is already in list, skipping")
                return
        newsrc = Source(name)
        print(f"Added source {newsrc.name}")
        self.sources.append(newsrc)
    
    def get_source(self, name: str) -> Source:
        for s in self.sources:
            if s.name == name:
                return s
        raise PipelineError(f"Could not find a source named '{name}'")
      
    # The money, we'll bisect our crf taking into account the percentage from various sources  
    def calc_target_crf(self):
        runtime_list = [0] * len(self.sources)
        
        # accumulate our runtimes
        for e in self.episodes:
            src_idx = self.sources.index(e.source)
            runtime_list[src_idx] += e.duration_src
            
        def weighted_crf(crf):
            # print(f"Checking crf {crf}")
            total_data_used = 0 # in bytes
            for i in range(0, len(runtime_list)):
                bitrate = self.sources[i].model.bitrate_given_crf(crf)
                total_data_used += (bitrate/8) * (runtime_list[i]/1000)
            return (total_data_used + self.total_audio_size) - self.TARGET_SIZE
        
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
            # Debug output
            print(f"the values of runtime_list are {runtime_list}")
            print("Estimated bitrate per source:")
            for i in range(0, len(self.sources)):
            # for s in self.sources:
                bitrate = self.sources[i].model.bitrate_given_crf(result.root)
                data_usage = (bitrate/8) * (runtime_list[i]/1000)
                data_usage_perc = (data_usage / self.TARGET_SIZE) * 100
                print(f"{self.sources[i].name}: {bitrate/1000}kbps")
                print(f"{data_usage/1000:.3f}kB, or {data_usage_perc:.3f}% of the total disc capacity")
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

    def add_episode(self, episode: Episode):
        """Register an already-built Episode with this project.

        Callers (e.g. project_loader) construct the Episode directly so we
        don't have to mirror Episode.__init__'s signature here. This method
        only handles project-level concerns: dedup, default-source fallback,
        and applying project-wide encode-passthrough flags.
        """
        # TODO: make sure we don't add episodes if they already,
        # right now just do a simple number check
        for e in self.episodes:
            if e.ep_num == episode.ep_num:
                print("An episode of this number has already been added, skipping")
                return

        # If the caller didn't pin an origin source, fall back to the first
        # project source (creating a default one if the project has none).
        if episode.source is None:
            if len(self.sources) == 0:
                self.add_source("Default")
            episode.source = self.sources[0]

        # If we don't have to burn in the subs we can save the passed src as the final data to be muxxed.
        # Audio isn't handled here as process_audio has to check its codec first.
        if not self.hardsub_all:
            episode.sub_enc = episode.sub_src

        self.episodes.append(episode)
        print(f"Added episode {episode.ep_num} - {episode.ep_name}: {episode.vid_src}")
        print("From source: " + episode.source.name)
        
    def _record_size_history(self, percent_off):
        """Append a size-error data point and mirror it to the UI's History bar.
        Keeps the persisted list and the live display in sync from one call site.
        """
        self.size_history.append(percent_off)
        if self.ui is not None:
            self.ui.append_history(percent_off)

    @staticmethod
    def _resolve_stream(e: Episode, label, src, info):
        """Work out which file one of an episode's streams comes from.

        Returns (src, MediaInfo), falling back to the video file when the stream
        doesn't have a file of its own.
        """
        if not src or src == e.vid_src:
            print(f"{label.capitalize()} source is the same as video")
            return e.vid_src, e.media_info
        if not info:
            print(f"Parsing separate {label} source {src}")
            info = MediaInfo.parse(src)
        return src, info

    def _check_track_numbers(self):
        """Raise a PipelineError listing every track option that asks for a track its
        file doesn't have."""
        problems = []
        for e in self.episodes:
            wanted = [("aud_track", e.aud_track, e.audio_info.audio_tracks, "audio", e.aud_src)]
            # Having no subtitles at all is fine. Burning in an .srt uses the whole file,
            # so the track number doesn't matter there
            if e.sub_info.text_tracks and not (self.hardsub_all and e.sub_src.suffix.lower() == ".srt"):
                wanted.append(("sub_track", e.sub_track, e.sub_info.text_tracks, "subtitle", e.sub_src))
            if e.hardsub_src and not self.hardsub_all and e.hardsub_src.suffix.lower() != ".srt":
                wanted.append(("hardsub_track", e.hardsub_track, e.hardsub_info.text_tracks, "subtitle", e.hardsub_src))
            problems += [f"episode {e.ep_num}: {option} is {track}, but {src} has {len(tracks)} {kind} track(s)"
                         for option, track, tracks, kind, src in wanted if track >= len(tracks)]
        if problems:
            raise PipelineError("\n".join(["Some tracks don't exist (they're counted from 0):",
                                           *(f"  - {p}" for p in problems)]))

    def scan_episodes(self):
        #self.total_duration = 0
        # Loop through the eps and gather MediaInfo
        for e in self.episodes:
            if e.scanned and e.media_info:
                print("Media Info already scanned")
                continue
            print("Unscanned file detected")
            print(f"Parsing vid source {e.vid_src}")
            e.media_info = MediaInfo.parse(e.vid_src)
            # print(e.media_info.to_json())
            e.aud_src, e.audio_info = self._resolve_stream(e, "audio", e.aud_src, e.audio_info)
            e.sub_src, e.sub_info = self._resolve_stream(e, "sub", e.sub_src, e.sub_info)
            # Either hardsub option on its own is enough to ask for a hardsub
            if e.hardsub_src or e.hardsub_track is not None:
                e.hardsub_src, e.hardsub_info = self._resolve_stream(e, "hardsub", e.hardsub_src, e.hardsub_info)
                if e.hardsub_track is None:
                    e.hardsub_track = 0

            if e.media_info:
                e.duration_src = float(e.media_info.video_tracks[0].duration)
                #self.total_duration += e.duration_src
                e.scanned = True
                print(f"Scanned file of duration: {e.duration_src}ms")
                #print(e.media_info.to_data())
                
            # Mark up extra flags, like interlacing and framerate
            video_info = e.media_info.video_tracks[0]
            if video_info.hdr_format is not None:
                print("Detected an HDR file")
                e.hdr = True
            if video_info.scan_type and (video_info.scan_type == "Interlaced"):
                print("This video source is interlaced, adding tag")
                e.interlaced = True
            if video_info.framerate_num and video_info.framerate_den:
                print("Detected frame rate attribute, setting")
                e.framerate = video_info.framerate_num + "/" + video_info.framerate_den
                
                
        print("Scanned all files")
        self._check_track_numbers()

        if self.hdr:
            # Dolby Vision profile 5 has its own colors and no HDR10 picture to fall back on
            profile_5 = [str(e.vid_src) for e in self.episodes
                         if re.match(r"dv\w+\.05", e.media_info.video_tracks[0].hdr_format_profile or "")]
            if profile_5:
                # TODO: convert these to HDR10 instead of refusing them
                raise PipelineError(
                    "These files are Dolby Vision profile 5, which would come out with the wrong colors in an HDR "
                    "project. Remove 'hdr: true' to convert them to SDR, or use a different source:\n  "
                    + "\n  ".join(profile_5))
        
        # Go through and accumulate the duration
        self.total_duration = 0
        for e in self.episodes:
            self.total_duration += e.duration_src
            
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
        for e in self.episodes:
            if e.subs_extracted:
                print(f"Episode {e.ep_num}'s subs and fonts have already been extracted")
                continue
            self.ui.update_task("Subs", e.ep_num, len(self.episodes))
            has_subs = bool(e.sub_info and e.sub_info.text_tracks)
            if not has_subs:
                print(f"Episode {e.ep_num} does not have a sub track")
                e.sub_enc = None

            # Extract the attachments (fonts) from whichever file we're burning in subs from
            if self.hardsub_all:
                font_src, font_info = e.sub_src, e.sub_info
            else:
                font_src, font_info = e.hardsub_src, e.hardsub_info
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
                    print(f"{e.ep_num} does not have subtitle attachments")
                else:
                    mkv_extract(font_src, "attachments", self.fonts_dir, list(range(1,len(subnames)+1)), subnames,
                                ui_manager=self.ui)
            def _extract_sub(src, info, track, name, convert_to_srt):
                t = info.text_tracks[track]
                fmt = (t.format or t.codec_id or "").lower()
                return extract_sub_track(src, track, self.workdir, name + str(e.ep_num),
                                         self.ui, convert_to_srt=convert_to_srt, sub_format=fmt)

            # Extract a sidecar for the ffmpeg hardsub filter (keep ASS/etc, convert Timed Text)
            if self.hardsub_all:
                if has_subs:
                    if e.sub_src.suffix.lower() != ".srt":
                        e.sub_enc = _extract_sub(e.sub_src, e.sub_info, e.sub_track, "sub", False)
                    else:
                        e.sub_enc = e.sub_src
                    e.sub_track = 0
            elif e.hardsub_src:
                if e.hardsub_src.suffix.lower() != ".srt":
                    e.hardsub_src = _extract_sub(e.hardsub_src, e.hardsub_info, e.hardsub_track, "hsub", False)
                    e.hardsub_track = 0
                e.hardsub_enc = e.hardsub_src
                print(f"Final hardsub source configured")

            # Mux-bound track: extract/convert only when needed; keep
            # SubRip-compatible text tracks directly from the source container.
            if has_subs and not self.hardsub_all:
                sub_track_info = e.sub_info.text_tracks[e.sub_track]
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
                        f"Subtitle track {e.sub_track} is already SubRip-compatible "
                        f"({sub_fmt or sub_codec_id}), keeping original stream for muxing"
                    )
                    e.sub_enc = e.sub_src
                else:
                    print(
                        f"Subtitle track {e.sub_track} is {sub_fmt or sub_codec_id or 'unknown'}, "
                        f"extracting/converting for muxing"
                    )
                    e.sub_enc = _extract_sub(
                        e.sub_src,
                        e.sub_info,
                        e.sub_track,
                        "sub",
                        True,
                    )
                    e.sub_track = 0
                    e.sub_info = MediaInfo.parse(e.sub_enc)
                    print(f"Final sub source configured")

            e.subs_extracted = True

        self.save()
            
        
    def _run_encode(self, ep: Episode, crf, out_path, **clip) -> Path:
        """Encode an episode's video with the project's settings.

        Everything that encodes video goes through here, so that profiling
        measures exactly what the real passes will run. `clip` can limit how much
        of the episode is encoded, using encode_video's start_time/stop_time.
        """
        return encode_video(ep,
                            out_path=out_path,
                            crf=crf,
                            profile=self.profile,
                            hardsub_all=self.hardsub_all,
                            fontsdir=self.fonts_dir.absolute(),
                            cropstring=self.cropstring,
                            scalestring=self.scalestring,
                            videotune=self.videotune,
                            keephdr=self.hdr,
                            two_pass=self.two_pass,
                            ui_manager=self.ui,
                            **clip)

    def encode_vid(self, ep: Episode, crf, force=False):
        if ep.vid_enc and not force:
            print(f"Encoded video file found at {ep.vid_enc}, skipping...")
            return
        print(f"Encoding video {ep.ep_num} - {ep.ep_name}")
        self.ui.update_task("Ep", ep.ep_num, len(self.episodes))
        self.ui.update_status(f"Encoding video with {self._rate_str(crf)}")
        ep.vid_enc = self._run_encode(ep, crf, self.workdir)

        print(f"Saved encoded video to {ep.vid_enc}")
        self.ui.update_episode_progress(100.0)
        self.save()
        
    def finalize_episode(self, ep: Episode):
        self.ui.update_task("Mux", ep.ep_num, len(self.episodes))
        self.ui.update_status(f"Muxing {ep.ep_name}")
        ep.final = mux_mkv(ep, self.outputdir, ui_manager=self.ui, hardsub_global=self.hardsub_all)
        print(f"Marked episode {ep.ep_name} as finalized")
        self.save()

    
    # Run this to build a baseline crf dataset and write it to a file as well
    # as the episode's source object    
    def profile_crf_curve(self, range_lo=20, range_hi=30) -> None:
        # How many points to profile. Our model needs at least 3 to fit
        stepsize = 4
        # High crf to low crf to save time in case we're monitoring live
        crfs = numpy.linspace(range_hi, range_lo, stepsize)
        
        # fix up our crfs with our rounding function
        crfs[:] = [self._snap_crf(c) for c in crfs]
        
        workpath = self._ensure_dir("./profile", "profiling")

        # We need a new profile curve for each unique video source
        profile_eps = []
        for s in self.sources:
            for e in self.episodes:
                if e.source == s:
                    print(f"Episode {e.ep_num} is of source {s.name}, using")
                    profile_eps.append(e)
                    break
        
        print(f"Need to profile {len(profile_eps)} episodes from {len(self.sources)} sources.")
        
        point = 0
        for ep in profile_eps:
            for crf in crfs:
                point += 1
            # while self.current_crf <= range_hi:
                if crf in ep.source.model.crf_data:
                    print(f"We've previously profiled point {crf}, skipping")
                    continue
                print(f"Profiling video with crf: {crf}")
                self.ui.update_status(f"Profiling video with crf: {crf}")
                self.ui.update_task("Profile", point, len(profile_eps) * len(crfs))
                result = self._run_encode(ep, crf, workpath,
                            #start_time=300, # start after openings
                            stop_time="01:00:00")
                            #stop_time="00:05:00") # Low value for testing

                info = MediaInfo.parse(result)
                
                # Uncomment for some extra debug info if need be
                # print(info.video_tracks[0].to_data())
        
                bitrate = info.video_tracks[0].bit_rate
                
                if bitrate is None:
                    raise PipelineError(f"Couldn't read the bitrate of the profiling encode {result}")
                # Add the data to our source object
                ep.source.model.add_data_point(crf, bitrate)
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
        for e in self.episodes:
            # print(e.media_info.audio_tracks[e.aud_track].to_data())
            if e.aud_enc:
                print("Encoded audio file found, skipping encode...")
                continue
            # Check our audio format and take the appropriate action
            track = e.audio_info.audio_tracks[e.aud_track]
            audformat = self._audio_codec_name(track)
            audformat_other = track.other_format[0]
            supported = audformat in self.profile.supported_audio_codecs
            if supported and not self.encode_aud:
                if audformat == "DTS" and audformat_other != "DTS":
                    print(f"Fancy DTS \"{audformat_other}\" detected, extracting elementary DTS")
                    self.ui.update_task("Audio", e.ep_num, len(self.episodes))
                    self.ui.update_status(f"Extracting DTS for episode {e.ep_num}")
                    e.aud_enc = extract_elementary_dts_audio(e,
                        out_path=self.workdir,
                        ui_manager=self.ui)
                    # Set the track to 0 for the new file
                    e.aud_track = 0
                    print(f"Saved DTS elementary stream to {e.aud_enc}")
                else:
                    print(f"Audio track of type {audformat} is valid, continuing")
            else:
                if supported:
                    print(f"{audformat} is supported, but we've been asked to encode the audio")
                else:
                    print(f"{audformat} isn't in the list of supported codecs, {self.profile.supported_audio_codecs}")
                print(f"Encoding episode {e.ep_num} audio")
                self.ui.update_task("Audio", e.ep_num, len(self.episodes))
                self.ui.update_status(f"Encoding audio for episode {e.ep_num}")
                # save audio file to episode class
                e.aud_enc = encode_audio(e,
                            out_path=self.workdir,
                            profile=self.profile,
                            ui_manager=self.ui)
                # Set the track to 0 for the new file
                e.aud_track = 0
                print(f"Saved encoded audio to {e.aud_enc}")
            self.save()
                
        
        # Loop over again to tally the audio size
        print("Re-calculating total audio size")
        self.total_audio_size = 0
        for e in self.episodes:
            # get the audio bitrate and add it to cumulative
            # re-scan if we've modified the audio somehow
            if e.aud_enc is not None:
                print(f"Re-scanning episode {e.ep_num} audio")
                e.audio_info = MediaInfo.parse(e.aud_enc)
            else:
                e.aud_enc = e.aud_src
            # print(e.aud_enc)
            # print(audio_info.audio_tracks[0].to_data())
            self.total_audio_size += e.audio_info.audio_tracks[e.aud_track].stream_size
        
        print(f"Processed all audio with a total stream size of {self.total_audio_size} bytes")
        print(f"or {(self.total_audio_size / self.TARGET_SIZE)*100:.3f}% of the disc")
    
    def check_size_threshhold(self, thresh=constants.THRESHHOLD):
        # Calculate the total size
        self.total_project_size = 0
        for e in self.episodes:
            if not e.final:
                raise PipelineError(f"Episode {e.ep_num} hasn't been finalized")
            self.total_project_size += MediaInfo.parse(e.final).tracks[0].file_size
        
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
    def approach_threshhold(self, crf_hint=None) -> bool:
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
        
        # We are starting new and haven't processed any episodes
        if not self.eps_to_process:
            print("Starting our processing step fresh")
            self.eps_to_process = self.episodes.copy()
            for e in self.eps_to_process:
                e.reset()
            # Figure out what crf to use
            if self.two_pass and not self.last_attempted_crf:
                if crf_hint:
                    print("Ignoring crf hint, 2-pass mode uses a calculated bitrate")
                self.current_crf = vid_aim * 8 / (self.total_duration / 1000)
                print(f"First 2-pass attempt, targeting a video bitrate of {self.current_crf/1e6:.3f} Mbps")
            elif crf_hint and not self.last_attempted_crf :
                print(f"We got a hint on where to start, beginning with crf {crf_hint}")
                self.current_crf = crf_hint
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
        self.encode_episodes(self.eps_to_process, self.current_crf)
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
    def encode_episodes(self, episode_list, crf):
        total_eps = len(self.episodes)
        current_idx = total_eps - len(episode_list) + 1

        # Add a new line here to print the current episode index
        print(f"Processing episode {current_idx} of {total_eps}")

        while episode_list:
            e = episode_list[0] # get a ref to the first element

            # Update overall progress
            still_to_encode = sum(ep.duration_src for ep in episode_list[1:] if not ep.vid_enc)
            self.ui.update_overall_progress(current_idx-1, total_eps, still_to_encode)
            self.ui.update_status(f"{self._rate_str(crf)} | Processing {e.ep_name}")

            # We haven't encoded
            if not e.vid_enc:
                self.encode_vid(e, crf)
                self.save()
                e.final = None # We've re-encoded so we'll need to re-finalize
            if not e.final:
                self.finalize_episode(e)
            # if everything went well, this is where we can remove the episode from the list.
            # When resuming it may have already been finalized, it's still done with.
            episode_list.pop(0)
            current_idx += 1
            self.save()
                

    # The project state machine
    # TODO: Put more resume logic into here and out of approach_threshhold
    def process_project(self, crf_hint=None):
        while self.project_state is not self.state.DONE:
            # The project hasn't been started
            if self.project_state is self.state.NEW:
                self.ui.update_status("Scanning media files...")
                # We need to scan the episodes to get our info
                self.scan_episodes()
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
                elif not crf_hint:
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
                while (not self.approach_threshhold(crf_hint)):
                    self.num_iterations += 1
                    self.passes_this_run += 1
                    self.save()
                self.project_state = self.state.DONE
                self.save()
                continue
            else:
                raise PipelineError(f"Don't know how to continue from project state {self.project_state}")

        print(f"Yay we're done after {self.num_iterations} tries")
        self.ui.update_status("Complete!")
        self.ui.update_episode_progress(100.0)
        self.ui.update_overall_progress(len(self.episodes), len(self.episodes))