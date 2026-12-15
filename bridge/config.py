"""Typed configuration, loaded from the environment (optionally a .env file) plus prompts/doorman.md."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

from dotenv import dotenv_values

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPT_PATH = REPO_ROOT / "prompts" / "doorman.md"
DEFAULT_TOPICS = ("tnsaxis:Call/State", "tnsaxis:Call/StateChange")
DEFAULT_ALIAS = "Rick"
ALIAS_PLACEHOLDER = "{ALIAS}"
MIN_PICKUP_SECONDS = 5

_TRUE = {"1", "true", "yes", "on", "y"}
_FALSE = {"0", "false", "no", "off", "n", ""}


class ConfigError(ValueError):
    """Configuration is missing or invalid."""


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ConfigError("not a boolean: %r" % value)


def parse_int(name: str, value: Optional[str], default: int, minimum: int = 0) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        n = int(value.strip())
    except ValueError:
        raise ConfigError("%s must be an integer, got %r" % (name, value))
    if n < minimum:
        raise ConfigError("%s must be >= %d, got %d" % (name, minimum, n))
    return n


def parse_pickup(value: Optional[str]) -> int:
    """PICKUP_AFTER_SECONDS: 0 (or unset) disables early pickup; otherwise at least 5 seconds."""
    n = parse_int("PICKUP_AFTER_SECONDS", value, 0, 0)
    if 0 < n < MIN_PICKUP_SECONDS:
        raise ConfigError("PICKUP_AFTER_SECONDS must be 0 (off) or >= %d, got %d" % (MIN_PICKUP_SECONDS, n))
    return n


def parse_host(value: str) -> Tuple[str, str]:
    """'192.0.2.10' | 'http://cam:8080/' -> (scheme, 'host[:port]'). Default scheme is https."""
    value = (value or "").strip()
    scheme = "https"
    m = re.match(r"^(https?)://", value, re.IGNORECASE)
    if m:
        scheme = m.group(1).lower()
        value = value[m.end():]
    value = value.split("/", 1)[0]
    return scheme, value


def clean_alias(value: Optional[str]) -> str:
    """Normalize DOORMAN_ALIAS: trim, collapse whitespace, fall back to the default, keep it short."""
    alias = " ".join((value or "").split())
    if not alias:
        return DEFAULT_ALIAS
    if len(alias) > 40:
        raise ConfigError("DOORMAN_ALIAS must be 40 characters or fewer")
    if "{" in alias or "}" in alias:
        raise ConfigError("DOORMAN_ALIAS must not contain braces")
    return alias


def render_prompt(text: str, alias: str = DEFAULT_ALIAS) -> str:
    """Substitute {ALIAS} in prompt text. Plain replacement, so other braces are left alone."""
    return text.replace(ALIAS_PLACEHOLDER, clean_alias(alias))


def load_prompt(path: Optional[Path] = None, alias: str = DEFAULT_ALIAS) -> str:
    text = Path(path or DEFAULT_PROMPT_PATH).read_text(encoding="utf-8")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return render_prompt(text.strip(), alias)


@dataclass(frozen=True)
class Config:
    xai_api_key: str = ""
    grok_voice: str = "rex"
    grok_model: str = "grok-voice-latest"
    intercom_scheme: str = "https"
    intercom_host: str = ""
    intercom_user: str = "root"
    intercom_pass: str = ""
    verify_tls: bool = False
    webhook_url: str = ""
    webhook_secret: str = ""
    max_call_seconds: int = 120
    idle_timeout_ms: int = 15000  # silence after Grok finishes speaking before the bridge nudges the visitor
    cooldown_seconds: int = 60
    pickup_after_seconds: int = 0  # 0 = off: answer only on NoAnswer; N>0 = answer after N s of unanswered ringing
    mic_gate_while_speaking: bool = False
    dry_run: bool = False
    doorman_alias: str = DEFAULT_ALIAS
    event_topics: Tuple[str, ...] = DEFAULT_TOPICS
    instructions: str = field(default="", repr=False)

    @property
    def base_url(self) -> str:
        return "%s://%s" % (self.intercom_scheme, self.intercom_host)

    @property
    def realtime_url(self) -> str:
        return "wss://api.x.ai/v1/realtime?model=%s" % self.grok_model

    def missing(self, *, need_grok: bool = True, need_intercom: bool = True) -> List[str]:
        out: List[str] = []
        if need_grok and not self.xai_api_key:
            out.append("XAI_API_KEY")
        if need_intercom:
            if not self.intercom_host:
                out.append("AXIS_INTERCOM_HOST")
            if not self.intercom_pass:
                out.append("AXIS_INTERCOM_PASS")
        return out

    def require(self, *, need_grok: bool = True, need_intercom: bool = True) -> "Config":
        missing = self.missing(need_grok=need_grok, need_intercom=need_intercom)
        if missing:
            raise ConfigError("missing required settings: " + ", ".join(missing))
        return self


def load_config(
    env: Optional[Mapping[str, str]] = None,
    env_file: Optional[os.PathLike] = None,
    prompt_path: Optional[Path] = None,
) -> Config:
    """Build a Config. Precedence: process env > .env file. Pass env= to bypass os.environ (tests)."""
    values = {}
    if env_file and Path(env_file).exists():
        values.update({k: v for k, v in dotenv_values(env_file).items() if v is not None})
    values.update(dict(os.environ if env is None else env))

    def get(name: str, default: str = "") -> str:
        return (values.get(name) or default).strip()

    scheme, host = parse_host(get("AXIS_INTERCOM_HOST"))
    alias = clean_alias(get("DOORMAN_ALIAS"))
    topics = tuple(t.strip() for t in get("AXIS_EVENT_TOPICS").split(",") if t.strip()) or DEFAULT_TOPICS
    return Config(
        xai_api_key=get("XAI_API_KEY"),
        grok_voice=get("GROK_VOICE", "rex").lower(),
        grok_model=get("GROK_MODEL", "grok-voice-latest"),
        intercom_scheme=scheme,
        intercom_host=host,
        intercom_user=get("AXIS_INTERCOM_USER", "root"),
        intercom_pass=values.get("AXIS_INTERCOM_PASS") or "",
        verify_tls=parse_bool(values.get("AXIS_VERIFY_TLS"), False),
        webhook_url=get("DOORMAN_WEBHOOK_URL"),
        webhook_secret=values.get("DOORMAN_WEBHOOK_SECRET") or "",
        max_call_seconds=parse_int("MAX_CALL_SECONDS", values.get("MAX_CALL_SECONDS"), 120, 10),
        idle_timeout_ms=parse_int("IDLE_TIMEOUT_MS", values.get("IDLE_TIMEOUT_MS"), 15000, 1000),
        cooldown_seconds=parse_int("COOLDOWN_SECONDS", values.get("COOLDOWN_SECONDS"), 60, 0),
        pickup_after_seconds=parse_pickup(values.get("PICKUP_AFTER_SECONDS")),
        mic_gate_while_speaking=parse_bool(values.get("MIC_GATE_WHILE_SPEAKING"), False),
        dry_run=parse_bool(values.get("DRY_RUN"), False),
        doorman_alias=alias,
        event_topics=topics,
        instructions=load_prompt(prompt_path, alias),
    )
