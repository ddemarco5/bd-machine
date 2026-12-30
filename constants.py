from dataclasses import dataclass

BD_SIZE = 25025314816 # bytes, BD-R single layer
BD_DL_SIZE = 50050629632 # BD-R dual layer

THRESHHOLD = .04 # 4% seems to be the best granularity we can get with nvenc cq mode
TWO_PASS_THRESHHOLD = .02 # bitrate mode is precise, the 4% window only exists for CQ granularity
THRESHHOLD_TARGET = THRESHHOLD / 2 # aim smack dab in the threshhold

# Smallest CQ increment hevc_nvenc will actually act on. Although ffmpeg stores
# -cq as 8.8 fixed-point, the NVIDIA driver only honors the top 2 bits of the
# fractional byte, giving an effective resolution of 0.25. Confirmed empirically
# via binary-search test across multiple base CQ values.
NVENC_CQ_STEP = 0.25

# Range we let the CRF/CQ search move in. 51 is the encoders' maximum, and nvenc
# treats a CQ of 0 as "automatic" so we stay above it.
CRF_MIN = 1
CRF_MAX = 51

# Full-project encode passes to attempt per run before giving up on the size target
MAX_PASSES = 10

# The kinds of HDR video we can make. HDR10+ and Dolby Vision sources come out as HDR10, as
# the encoders leave out what those add to it
HDR10 = "HDR10"
HLG = "HLG"
HDR_FORMATS = (HDR10, HLG)


@dataclass(frozen=True, kw_only=True)
class PlayerProfile:
    """What a target player can handle, and what we encode to for it.

    Fields without a default are required, so an incomplete profile fails on
    startup rather than partway through a project.
    """
    # video info
    video_codec: str
    video_level: str
    pixel_format: str
    resolution: tuple[int, int] # anything larger is scaled down to fit
    # What the player can show, out of HDR_FORMATS. HDR sources are kept in HDR if there are
    # any, unless the project or file says otherwise
    hdr_formats: tuple[str, ...]
    video_max_bitrate: str | None = None # required for hevc_nvenc, which uses it for 2-pass

    # audio info
    audio_codec: str # what we encode to if the source codec isn't supported
    audio_qual: str
    supported_audio_codecs: tuple[str, ...]

    # subtitle info
    # NOTE ts and m2ts do not support text subtitles, need subtitle editor or tsmuxer which have
    # font renderers to convert them
    subs_codec: str

    @property
    def is_10_bit(self) -> bool:
        return "10" in self.pixel_format

    def __post_init__(self):
        if self.video_codec == "hevc_nvenc" and not self.video_max_bitrate:
            raise ValueError("hevc_nvenc profiles need a video_max_bitrate")
        if self.hdr_formats and not self.is_10_bit:
            raise ValueError("HDR profiles need a 10-bit pixel_format")
        if unknown := set(self.hdr_formats) - set(HDR_FORMATS):
            raise ValueError(f"unknown hdr_formats: {', '.join(unknown)}")

    def __setstate__(self, state):
        # Projects saved before hdr_formats existed only have whether there's any
        state = dict(state)
        if "hdr" in state:
            state["hdr_formats"] = (HDR10,) if state.pop("hdr") else ()
        self.__dict__.update(state)


# https://www.sony.com/electronics/support/res/manuals/4579/f2b13b14d596d6574a73a689b5d4b0dc/45796631M.pdf
BDP_S3700 = PlayerProfile(
    video_codec="libx264",
    video_level="4.1",
    pixel_format="yuv420p",
    resolution=(1920,1080),
    hdr_formats=(),

    audio_codec="aac",
    audio_qual="10",
    # "Dolby Digital, LPCM, AAC, MP3, Vorbis" from the manual
    supported_audio_codecs=("AC-3","AAC","MP3","Vorbis"),

    subs_codec="text",
)

# this is what Greg has
# https://www.sony.com/electronics/support/res/manuals/4698/004dd925e705a2ef013ac81130d0ab2a/46984061M.pdf
UBP_X700 = PlayerProfile(
    # video_codec="libx265",
    video_codec="hevc_nvenc",
    video_level="5.1",
    video_max_bitrate="160M", # HEVC L5.1 High tier max bitrate / CPB size
    pixel_format="yuv420p10le",
    resolution=(3840,2160),
    hdr_formats=(HDR10,), # and Dolby Vision, which we can't make

    audio_codec="aac",
    audio_qual="10",
    # "Dolby Digital, LPCM, AAC, MP3, Vorbis" from the manual
    # NOTE: mkv playback does support dts audio contrary to the manual matrix. Potentially added in software update
    supported_audio_codecs=("E-AC-3","AC-3","DTS","AAC","MP3","Vorbis"),

    subs_codec="text",
)
