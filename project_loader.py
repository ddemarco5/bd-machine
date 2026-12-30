"""Build a Project from a YAML config file.

Schema (see example.yaml):

    project:
      work_dir: <path>         # required
      output_dir: <path>       # required
      fonts_dir: <path>        # required
      profile: <str>           # required, name of a PlayerProfile in `constants` (e.g. "UBP_X700")
      hdr: <bool>              # optional, defaults to the profile's
      hardsub: <bool>          # optional, default False
      encode_aud: <bool>       # optional
      target_size: <str>       # optional, name of a *_SIZE in `constants` (e.g. "BD_SIZE", "BD_DL_SIZE")
      cropstring: <str>        # optional
      scalestring: <str>       # optional
      videotune: <str>         # optional

    files:
      - vid_src: <path>        # required
        name: <str>            # required
        ep_num: <int>          # optional, for episodes of a show
        source: <int>          # optional, counted from 1, default 1
        hdr: <bool>            # optional, defaults to the project's
        hardsub: <bool>        # optional, defaults to the project's
        aud_track: <int>       # optional, default 0
        aud_lang: <str>        # optional, defaults to the audio track's own language tag
        sub_track: <int>       # optional, or none to leave them out. Defaults to the first text track,
                               # or to 0 with `hardsub`
        sub_lang: <str>        # optional, defaults to the subtitle track's own language tag
        aud_src: <path>        # optional
        sub_src: <path>        # optional
        hardsub_src: <path>    # optional, only used when `hardsub` is off
        hardsub_track: <int>   # optional, only used when `hardsub` is off

Project-level settings not covered above stay at the Project class defaults.
"""

import inspect
from pathlib import Path

import yaml

import constants
from errors import PipelineError
from media_file import MediaFile, NO_SUBS
from project import Project


PROFILES = {name: value for name, value in vars(constants).items() if isinstance(value, constants.PlayerProfile)}
TARGET_SIZES = {name: value for name, value in vars(constants).items() if name.endswith("_SIZE")}


# Each of these checks the value of the option called `key`, and returns what to use for it.
# YAML guesses types, so an unquoted 1920:40:0:20 is a number and a quoted "false" is text.

def _choice(choices):
    def convert(key, value):
        if not isinstance(value, str) or value not in choices:
            raise PipelineError(f"Unknown {key} {value!r}, expected one of: {', '.join(choices)}")
        return choices[value]
    return convert


def _bool(key, value):
    if not isinstance(value, bool):
        raise PipelineError(f"{key} has to be true or false without quotes, not {value!r}")
    return value


def _number(key, value):
    # bool is a kind of int in Python
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise PipelineError(f"{key} has to be a whole number, 0 or higher and without quotes, not {value!r}")
    return value


def _sub_track(key, value):
    return NO_SUBS if value == NO_SUBS else _number(key, value)


def _source(key, value):
    # Counted from 1 in the YAML, but MediaFile wants an index
    if _number(key, value) == 0:
        raise PipelineError(f"{key} is counted from 1, not 0")
    return value - 1


def _text(key, value):
    if not isinstance(value, str):
        raise PipelineError(f"{key} has to be text, put quotes around it (YAML read it as {value!r})")
    return value


def _name(key, value):
    if not _text(key, value).strip():
        raise PipelineError(f"{key} can't be empty")
    return value


def _optional(convert):
    """Also allow an empty value, meaning the option isn't used."""
    return lambda key, value: None if value is None else convert(key, value)


# Optional `project:` keys -> (Project attribute, conversion). Keys left out of
# the YAML keep the Project's current value.
OPTIONAL_SETTINGS = {
    "target_size": ("TARGET_SIZE", _choice(TARGET_SIZES)),
    "hdr": ("hdr", _optional(_bool)),
    "hardsub": ("hardsub_all", _bool),
    "encode_aud": ("encode_aud", _bool),
    "cropstring": ("cropstring", _optional(_text)),
    "scalestring": ("scalestring", _optional(_text)),
    "videotune": ("videotune", _optional(_text)),
}
REQUIRED_SETTINGS = ("work_dir", "output_dir", "fonts_dir", "profile")
PROJECT_KEYS = {*REQUIRED_SETTINGS, *OPTIONAL_SETTINGS}

# File keys -> conversion. Any that aren't listed are passed on as they are.
FILE_SETTINGS = {
    "vid_src": _text,
    "name": _name,
    "ep_num": _optional(_number),
    "source": _source,
    "hdr": _optional(_bool),
    "hardsub": _optional(_bool),
    "aud_src": _optional(_text),
    "sub_src": _optional(_text),
    "hardsub_src": _optional(_text),
    "aud_track": _number,
    "aud_lang": _optional(_text),
    "sub_track": _optional(_sub_track),
    "sub_lang": _optional(_text),
    "hardsub_track": _optional(_number),
}


def _check_mapping(cfg, where):
    if not isinstance(cfg, dict):
        raise PipelineError(f"{where} must be a list of 'key: value' options, not {cfg!r}")


def _check_unknown(cfg, known, where):
    unknown = set(cfg) - known
    if unknown:
        raise PipelineError(f"{where} has unknown keys: {sorted(unknown, key=str)}")


def _require(cfg, keys, where):
    missing = [k for k in keys if cfg.get(k) is None]
    if missing:
        raise PipelineError(f"{where} is missing required keys: {missing}")


def _config_changes(before, after) -> list:
    """Describe every option that differs between two configs."""
    def options(config):
        sections = {"project": config["project"]}
        sections |= {f"file entry {i}": file for i, file in enumerate(config["files"], start=1)}
        # Leaving an option empty is the same as leaving it out
        return {f"{section}: {key}": value for section, cfg in sections.items() if isinstance(cfg, dict)
                for key, value in cfg.items() if value is not None}

    before, after = options(before), options(after)
    def describe(value):
        return "not set" if value is None else repr(value)
    return [f"{option} was {describe(before.get(option))}, and is now {describe(after.get(option))}"
            for option in {**before, **after} if before.get(option) != after.get(option)]


def build_project_from_yaml(yaml_path, ui_manager=None):
    """Parse `yaml_path` and return a configured (but un-processed) Project."""
    yaml_path = Path(yaml_path)

    # Validate file extension
    if yaml_path.suffix.lower() not in ('.yaml', '.yml'):
        raise PipelineError(f"{yaml_path}: not a YAML file (expected .yaml or .yml extension)")

    try:
        with yaml_path.open("r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except OSError as e:
        raise PipelineError(f"Can't open {yaml_path}: {e.strerror}") from e
    except UnicodeDecodeError as e:
        raise PipelineError(f"{yaml_path} isn't saved as UTF-8 text") from e
    except yaml.YAMLError as e:
        raise PipelineError(f"{yaml_path} isn't valid YAML. If it's about a Windows path, use forward slashes "
                            f"or single quotes, as \\ has a special meaning in double quotes.\n{e}") from e

    if not isinstance(config, dict):
        raise PipelineError(f"{yaml_path}: top-level YAML must be a mapping")

    proj_cfg = config.get("project")
    if not proj_cfg:
        raise PipelineError(f"{yaml_path}: missing required 'project' section")

    _check_mapping(proj_cfg, f"{yaml_path}: 'project'")
    _check_unknown(proj_cfg, PROJECT_KEYS, f"{yaml_path}: 'project'")
    _require(proj_cfg, REQUIRED_SETTINGS, f"{yaml_path}: 'project'")

    if "episodes" in config:
        raise PipelineError(f"{yaml_path}: the 'episodes' section is now called 'files', "
                            "where 'name' is required and 'ep_num' is optional")
    _check_unknown(config, {"project", "files"}, yaml_path)
    files_cfg = config.get("files")
    if not files_cfg or not isinstance(files_cfg, list):
        raise PipelineError(f"{yaml_path}: 'files' must be a list with at least one file")

    # --- Project-level setup ---
    # Use the YAML filename (without extension) as the project name.
    name = yaml_path.stem
    proj = Project.load_or_build(name, ui_manager=ui_manager)

    # Work that's already done was based on the config, so it can't change halfway
    if proj.config:
        changes = _config_changes(proj.config, config)
        if changes:
            raise PipelineError("\n".join([
                f"{yaml_path} has changed since this project was started:",
                *(f"  - {change}" for change in changes),
                f"To start over with the new config, delete {Path(f'{name}.pkl').absolute()} and run it again. "
                "To continue where you left off, undo the changes."]))
    elif proj.files:
        print("This project was saved without its config, so changes made to it before now can't be detected")
    proj.config = config

    proj.set_work_dir(_text("work_dir", proj_cfg["work_dir"]))
    proj.set_output_dir(_text("output_dir", proj_cfg["output_dir"]))
    proj.set_fonts_dir(_text("fonts_dir", proj_cfg["fonts_dir"]))
    proj.profile = _choice(PROFILES)("profile", proj_cfg["profile"])

    for key, (attr, convert) in OPTIONAL_SETTINGS.items():
        if key in proj_cfg:
            setattr(proj, attr, convert(key, proj_cfg[key]))

    # --- Files ---
    # Build MediaFile instances directly from each YAML entry and hand them to
    # the project. The accepted keys are derived from MediaFile.__init__'s
    # signature so adding a new field to MediaFile is picked up here
    # automatically — no Project.add_file passthrough to keep in sync.
    file_keys = set(inspect.signature(MediaFile.__init__).parameters) - {"self"}
    files = []
    for i, cfg in enumerate(files_cfg, start=1):
        where = f"{yaml_path}: file entry {i}"
        _check_mapping(cfg, where)
        _check_unknown(cfg, file_keys, where)
        _require(cfg, ["vid_src", "name"], where)
        settings = {key: FILE_SETTINGS[key](f"{where}: {key}", value) if key in FILE_SETTINGS else value
                    for key, value in cfg.items()}
        file = MediaFile(**settings)
        for other, earlier in enumerate(files, start=1):
            if file.clashes_with(earlier):
                raise PipelineError(f"{where} has the same ep_num or output filename as entry {other}: "
                                    f"{file.title!r} and {earlier.title!r}")
        files.append(file)
    # A saved project already has its files
    if not proj.files:
        for file in files:
            proj.add_file(file)

    return proj
