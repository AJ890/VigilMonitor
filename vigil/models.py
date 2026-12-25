"""Validated configuration models. Everything stored as JSON in the database goes through these."""
from __future__ import annotations

import re
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}\Z")  # not $, which also matches before a final newline
MASK = "********"  # what the API shows instead of a stored secret; sending it back keeps the old value

LABELS = ("person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat", "bird", "horse",
          "sheep", "cow", "bear", "backpack", "handbag", "suitcase", "boat", "train")


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


# A plain file name: no folders, and nothing Windows refuses.
MODEL_FILE = r"[^/\\:*?\"<>|\x00-\x1f]{1,200}\.(?i:onnx)"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class Zone(Model):
    id: str = Field(default_factory=lambda: new_id("zone"))
    name: str = Field(min_length=1, max_length=60)
    # zone: area of interest. line: tripwire (exactly 2 points). mask: motion and objects here are ignored.
    kind: Literal["zone", "line", "mask"] = "zone"
    points: list[tuple[float, float]]  # normalised 0..1, origin top-left
    objects: list[str] = []  # empty = every label the camera detects
    loiter_seconds: int = Field(default=0, ge=0, le=3600)  # zone only; 0 = off
    direction: Literal["both", "a_to_b", "b_to_a"] = "both"  # line only, see docs/ARCHITECTURE.md

    @model_validator(mode="after")
    def _shape(self):
        need = 2 if self.kind == "line" else 3
        if len(self.points) < need or (self.kind == "line" and len(self.points) != 2) or len(self.points) > 40:
            raise ValueError("a line needs exactly 2 points; a zone or mask needs 3 to 40")
        if any(not (0 <= v <= 1) for p in self.points for v in p):
            raise ValueError("points must be between 0 and 1")
        return self


class DetectConfig(Model):
    enabled: bool = True  # False = motion only, no AI
    model: str = Field(default="", pattern=f"^({MODEL_FILE})?$")  # "" = Settings.detector_model
    width: int = Field(default=640, ge=160, le=1920)  # frames are downscaled to at most this width
    fps: float = Field(default=5, ge=0.5, le=15)
    objects: list[str] = ["person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat"]
    min_score: float = Field(default=0.45, ge=0.05, le=0.99)
    motion_sensitivity: int = Field(default=60, ge=1, le=100)  # higher = more sensitive
    motion_limit: int = Field(default=0, ge=0, le=95)  # percent of "Motion now"; less movement than this counts as none
    tamper: bool = True  # covered / blurred / moved camera

    @field_validator("objects")
    @classmethod
    def _labels(cls, v):
        bad = [x for x in v if x not in LABELS]
        if bad:
            raise ValueError(f"unknown object labels: {bad}")
        return v


class RecordConfig(Model):
    mode: Literal["off", "continuous", "motion", "objects"] = "motion"
    pre_seconds: int = Field(default=5, ge=0, le=60)
    post_seconds: int = Field(default=10, ge=1, le=300)
    retain_days: float = Field(default=3, ge=0, le=3650)  # footage without an event
    event_retain_days: float = Field(default=14, ge=0, le=3650)  # footage that overlaps an event


class OnvifConfig(Model):
    host: str = ""
    port: int = Field(default=80, ge=1, le=65535)
    username: str = ""
    password: str = ""
    profile: str = ""
    ptz: bool = False


class Camera(Model):
    id: str
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    watch_only: bool = False  # live video only: no footage, events or alerts, whatever `detect` and `record` say
    main_url: str = Field(max_length=1024)  # full quality: recorded, and shown when one camera is focused
    sub_url: str = Field(default="", max_length=1024)  # small stream: analysed, and shown in the grid
    transport: Literal["tcp", "udp"] = "tcp"
    accept_any_certificate: bool = False  # rtsps/https cameras with a self-signed certificate
    audio: bool = True
    hwaccel: Literal["auto", "none", "vaapi", "qsv", "cuda", "d3d11va", "dxva2", "videotoolbox", "v4l2m2m", "drm"] = "auto"
    detect: DetectConfig = DetectConfig()
    record: RecordConfig = RecordConfig()
    zones: list[Zone] = Field(default=[], max_length=32)
    onvif: OnvifConfig = OnvifConfig()
    order: int = 0

    @field_validator("id")
    @classmethod
    def _id(cls, v):
        if not ID_RE.match(v):
            raise ValueError("id must be lowercase letters, digits, '-' or '_'")
        return v


class Target(Model):
    """A place footage is copied to. Options by kind (see docs/ARCHITECTURE.md):
    path   {"path"}                                       local disk, mounted NAS share, or Windows UNC path
    smb    {"host","port","share","folder","username","password","encrypt"}   native SMB, no mount needed
    s3     {"endpoint","region","bucket","prefix","access_key","secret_key","secure"}  any S3-compatible cloud
    rclone {"remote","folder"}                            anything rclone supports (Drive, OneDrive, Azure, SFTP...)
    """
    id: str = Field(default_factory=lambda: new_id("target"))
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["path", "smb", "s3", "rclone"]
    enabled: bool = True
    what: Literal["all", "events"] = "events"
    retain_days: float = Field(default=30, ge=0, le=3650)  # 0 = keep forever
    max_gb: float = Field(default=0, ge=0)  # 0 = no limit
    bandwidth_kbps: int = Field(default=0, ge=0)  # kilobits per second, 0 = unlimited
    options: dict[str, Any] = {}


class Channel(Model):
    """A notification channel plus the filter that decides what it receives. Options by kind:
    webhook {"url","secret"}   ntfy {"server","topic","token"}   telegram {"bot_token","chat_id"}
    email {"host","port","security":"starttls|tls|none","username","password","sender","to"}
    mqtt {"host","port","username","password","tls","topic"}
    """
    id: str = Field(default_factory=lambda: new_id("notify"))
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["webhook", "ntfy", "telegram", "email", "mqtt"]
    enabled: bool = True
    options: dict[str, Any] = {}
    snapshot: bool = True
    cameras: list[str] = []  # empty = all
    labels: list[str] = []  # empty = all
    kinds: list[Literal["object", "motion", "line", "loiter", "tamper", "offline", "storage"]] = \
        ["object", "line", "loiter", "tamper", "offline", "storage"]
    zones_only: bool = False  # object events only when a zone was entered
    hours: tuple[int, int] | None = None  # local hours, e.g. (22, 6); None = always
    cooldown_seconds: int = Field(default=60, ge=0, le=86400)  # per camera and kind


class Settings(Model):
    """Global settings (one JSON row)."""
    site_name: str = Field(default="Vigil", min_length=1, max_length=60)
    power: Literal["eco", "balanced", "performance"] = "balanced"
    detector_model: str = Field(default="yolox_nano.onnx", pattern=f"^{MODEL_FILE}$")
    detector_provider: str = "auto"  # auto, cpu, openvino, directml, cuda, coreml...
    detector_threads: int = Field(default=0, ge=0, le=32)  # 0 = chosen from power profile
    segment_seconds: int = Field(default=10, ge=4, le=60)
    max_local_gb: float = Field(default=50, ge=0)  # 0 = only the free-space floor applies
    min_free_gb: float = Field(default=5, ge=0.5)
    notifications_paused_until: float = 0  # unix time; -1 = paused until resumed
    channels: list[Channel] = Field(default=[], max_length=32)
    # Optional: send one event snapshot to the Claude API for a one-sentence description. Off by default.
    describe_enabled: bool = False
    describe_model: str = "claude-haiku-5-5"
    describe_api_key: str = ""
    describe_max_per_hour: int = Field(default=30, ge=1, le=1000)


SECRET_KEYS = {"password", "secret", "secret_key", "token", "bot_token", "describe_api_key"}
