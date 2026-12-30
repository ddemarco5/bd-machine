import re
from pathlib import Path

import constants


def _safe_filename(name: str) -> str:
    """Replace characters that Windows doesn't allow in filenames."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)


def _mkvmerge_track_id(track) -> int:
    """The number mkvmerge gives a track, which is its position in the file whatever
    its type. MediaInfo has that as "2", or "0-2" in transport streams, and leaves it
    out for files that are a single stream (.ac3, .srt).
    """
    return int((track.streamorder or "0").split("-")[-1])


# Given as sub_track to leave the subtitles out
NO_SUBS = "none"


def is_image_sub(track) -> bool:
    """Is this MediaInfo track a PGS or VobSub subtitle, which are pictures instead of text?"""
    return (track.format or "").lower() in ("pgs", "vobsub")


class MediaFile:
    """One video of the project, such as a movie or an episode, and everything that
    goes with it."""

    # Projects saved before these existed don't have them
    hardsub = None
    source_hlg = False

    def __init__(self, vid_src, name, ep_num=None, source=0, hdr=None, hardsub=None, aud_src=None, hardsub_src = None, hardsub_track = None, sub_src=-1, sub_track=None, aud_track=0, aud_lang=None, sub_lang=None):
        
        # General bookkeeping info
        self.name = name
        # Only for episodes of a show, and only used to name and order the output
        self.ep_num = ep_num
        # Position in the project counted from 1, set by Project.add_file. Unlike ep_num
        # every file has one, so our intermediate files are named after it
        self.number = None
        self.media_info = None
        # Keep HDR in the output? None leaves it to the project, see Project.keeps_hdr
        self.hdr = hdr
        # Burn sub_track into the video? None leaves it to the project, see Project.burns_in_subs
        self.hardsub = hardsub
        # Is the source HDR? Set by Project.scan_files
        self.source_hdr = False
        # Does its HDR use HLG, instead of the PQ that HDR10 and Dolby Vision use?
        self.source_hlg = False
        # Width and height of the source, set by Project.scan_files
        self.resolution = None
        
        # Is this source interlaced? If so, we need to record that as well as its fps
        self.interlaced = False
        # This will be a string in the form of numerator/denominator to pass to ffmpeg
        self.framerate = None
        
        # This can be set per-file or in a project-wide variable.
        # The actual hardsub_src value is assigned further down alongside the
        # other path-typed source attributes (aud_src/sub_src), so we only
        # initialize the companion media-info field here.
        self.hardsub_track = hardsub_track
        self.hardsub_info = None
        
        # Index into Project.sources. Files that compress alike share one
        self.source = source
        
        # video track usage identifier
        self.vid_track = 0
        # audio track usage identifier
        self.aud_track = aud_track
        self.audio_info = None
        # When the audio starts compared to the video in the source, and when the audio we're
        # muxing starts, both in ms, or None if unknown. Set by Project.scan_files and process_audio
        self.aud_offset = None
        self.aud_start = None
        # Languages to tag the tracks with. Project.scan_files copies them from the
        # source, unless they were given
        self.aud_lang = aud_lang
        self.sub_lang = sub_lang
        # subs track usage identifier, or NO_SUBS. Project.scan_files picks one if it's None,
        # and leaves it at None if there's nothing to use
        self.sub_track = sub_track
        self.sub_info = None
        self.subs_extracted = False
        
        # Source information
        self.scanned = False
        self.vid_src = Path(vid_src)
        self.aud_src = None
        self.hardsub_src = None
        self.sub_src = None
        # sub_src=-1 is a sentinel meaning "default to vid_src". Resolve it
        # first so the truthy check below doesn't try Path(-1).
        if sub_src == -1:
            sub_src = self.vid_src
        if aud_src:
            self.aud_src = Path(aud_src)
        if sub_src:
            self.sub_src = Path(sub_src)
        if hardsub_src:
            self.hardsub_src = Path(hardsub_src)
            
        self.duration_src = None

        
        # Encoded (Sink) information
        self.vid_enc = None
        self.aud_enc = None
        self.sub_enc = None
        # Only populated when hardsub_src is burned in, instead of sub_track
        # (see Project.burns_in_subs).
        self.hardsub_enc = None
        
        # Have we finished processing
        self.final = None
        
    @property
    def title(self) -> str:
        """What to call this file in messages, "01 - Pilot" or just "Some Movie"."""
        return self.name if self.ep_num is None else f"{self.ep_num:02} - {self.name}"

    @property
    def hdr_format(self) -> str | None:
        """Which of constants.HDR_FORMATS this will be if it's kept in HDR, or None for SDR sources."""
        if not self.source_hdr:
            return None
        return constants.HLG if self.source_hlg else constants.HDR10

    @property
    def output_filename(self) -> str:
        return _safe_filename(self.title) + ".mkv"

    def clashes_with(self, other) -> bool:
        """Is `other` the same episode, or would it be written to the same output file?"""
        same_episode = self.ep_num is not None and self.ep_num == other.ep_num
        # Windows doesn't care about case
        return same_episode or self.output_filename.lower() == other.output_filename.lower()

    # resets audio and video processing status    
    def reset(self, video=True, audio=False):
        if video:
            self.vid_enc = None
        if audio:
            self.aud_enc = None
        self.final = None
        
    def get_vid_tracknum_absolute(self):
        # Video tracks essentially always come first
        return self.vid_track
        
    def get_aud_tracknum_absolute(self):
        return _mkvmerge_track_id(self.audio_info.audio_tracks[self.aud_track])
       
    def get_sub_tracknum_absolute(self):
        return _mkvmerge_track_id(self.sub_info.text_tracks[self.sub_track])
