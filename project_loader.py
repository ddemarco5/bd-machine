"""Build a Project from a YAML config file.

Schema (see example.yaml):

    project:
      work_dir: <path>         # required
      output_dir: <path>       # required
      fonts_dir: <path>        # required
      profile: <str>           # required, name of a PlayerProfile in `constants` (e.g. "UBP_X700")
      hdr: <bool>              # optional, default False
      hardsub: <bool>          # optional, default False
      encode_aud: <bool>       # optional
      target_size: <str>       # optional, name of a *_SIZE in `constants` (e.g. "BD_SIZE", "BD_DL_SIZE")
      cropstring: <str>        # optional
      scalestring: <str>       # optional
      videotune: <str>         # optional

    sources:                   # optional; if omitted a default source is auto-created
      - name: <str>

    episodes:
      - ep_num: <int>          # required, unique
        vid_src: <path>        # required
        name: <str>            # optional
        source: <str>          # optional, must match a name under `sources:`
        aud_track: <int>       # optional, default 0
        sub_track: <int>       # optional, default 0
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
from episode import Episode
from errors import PipelineError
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


def _text(key, value):
    if not isinstance(value, str):
        raise PipelineError(f"{key} has to be text, put quotes around it (YAML read it as {value!r})")
    return value


def _optional(convert):
    """Also allow an empty value, meaning the option isn't used."""
    return lambda key, value: None if value is None else convert(key, value)


# Optional `project:` keys -> (Project attribute, conversion). Keys left out of
# the YAML keep the Project's current value.
OPTIONAL_SETTINGS = {
    "target_size": ("TARGET_SIZE", _choice(TARGET_SIZES)),
    "hdr": ("hdr", _bool),
    "hardsub": ("hardsub_all", _bool),
    "encode_aud": ("encode_aud", _bool),
    "cropstring": ("cropstring", _optional(_text)),
    "scalestring": ("scalestring", _optional(_text)),
    "videotune": ("videotune", _optional(_text)),
}
REQUIRED_SETTINGS = ("work_dir", "output_dir", "fonts_dir", "profile")
PROJECT_KEYS = {*REQUIRED_SETTINGS, *OPTIONAL_SETTINGS}

# Episode keys that need checking, the others can be anything
EPISODE_CHECKS = {
    "ep_num": _number,
    "vid_src": _text,
    "aud_src": _optional(_text),
    "sub_src": _optional(_text),
    "hardsub_src": _optional(_text),
    "aud_track": _number,
    "sub_track": _number,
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


def build_project_from_yaml(yaml_path, ui_manager=None):
    """Parse `yaml_path` and return a configured (but un-processed) Project."""
    yaml_path = Path(yaml_path)

    # Validate file extension
    if yaml_path.suffix.lower() not in ('.yaml', '.yml'):
        raise PipelineError(f"{yaml_path}: not a YAML file (expected .yaml or .yml extension)")

    with yaml_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    if not isinstance(config, dict):
        raise PipelineError(f"{yaml_path}: top-level YAML must be a mapping")

    proj_cfg = config.get("project")
    if not proj_cfg:
        raise PipelineError(f"{yaml_path}: missing required 'project' section")

    _check_mapping(proj_cfg, f"{yaml_path}: 'project'")
    _check_unknown(proj_cfg, PROJECT_KEYS, f"{yaml_path}: 'project'")
    _require(proj_cfg, REQUIRED_SETTINGS, f"{yaml_path}: 'project'")

    episodes_cfg = config.get("episodes") or []
    if not isinstance(episodes_cfg, list):
        raise PipelineError(f"{yaml_path}: 'episodes' must be a list")

    sources_cfg = config.get("sources") or []
    if not isinstance(sources_cfg, list):
        raise PipelineError(f"{yaml_path}: 'sources' must be a list")

    # --- Project-level setup ---
    # Use the YAML filename (without extension) as the project name.
    name = yaml_path.stem
    proj = Project.load_or_build(name, ui_manager=ui_manager)

    proj.set_work_dir(_text("work_dir", proj_cfg["work_dir"]))
    proj.set_output_dir(_text("output_dir", proj_cfg["output_dir"]))
    proj.set_fonts_dir(_text("fonts_dir", proj_cfg["fonts_dir"]))
    proj.profile = _choice(PROFILES)("profile", proj_cfg["profile"])

    for key, (attr, convert) in OPTIONAL_SETTINGS.items():
        if key in proj_cfg:
            setattr(proj, attr, convert(key, proj_cfg[key]))

    # --- Sources ---
    for src in sources_cfg:
        _check_mapping(src, f"{yaml_path}: a source")
        _check_unknown(src, {"name"}, f"{yaml_path}: a source")
        _require(src, ["name"], f"{yaml_path}: a source")
        proj.add_source(src["name"])

    # --- Episodes ---
    # Build Episode instances directly from each YAML entry and hand them to
    # the project. The accepted keys are derived from Episode.__init__'s
    # signature so adding a new field to Episode is picked up here
    # automatically — no Project.add_episode passthrough to keep in sync.
    # `source` is the YAML's name for origin_src, which takes a Source.
    ep_keys = set(inspect.signature(Episode.__init__).parameters) - {"self", "origin_src"} | {"source"}
    seen = set()
    for i, ep in enumerate(episodes_cfg, start=1):
        where = f"{yaml_path}: episode entry {i}"
        _check_mapping(ep, where)
        _require(ep, ["ep_num", "vid_src"], where)
        _check_unknown(ep, ep_keys, f"{yaml_path}: episode {ep['ep_num']!r}")
        for key, check in EPISODE_CHECKS.items():
            if key in ep:
                check(f"{where}: {key}", ep[key])
        if ep["ep_num"] in seen:
            raise PipelineError(f"{where} has the same ep_num as an earlier one: {ep['ep_num']}")
        seen.add(ep["ep_num"])
        kwargs = {k: v for k, v in ep.items() if k != "source"}
        origin_src = proj.get_source(ep["source"]) if "source" in ep else None
        episode = Episode(origin_src=origin_src, **kwargs)
        proj.add_episode(episode)

    return proj
