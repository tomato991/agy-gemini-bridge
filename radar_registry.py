#!/usr/bin/env python3
"""Multi-project Frontier Radar declarative registry loader and schema validator.

Pure Python 3.8+ stdlib only (JSON-based, zero PyYAML dependency). Fail-closed
validation guarantees safe project/topic identifiers, deterministic SPDX policy
defaults, and out-of-repo read-only projection roots.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from _bridge_util import _atomic_write_json, resolve_bridge_root

RADAR_REGISTRY_SCHEMA = "agy_bridge.radar_registry.v1"
DEFAULT_RADAR_CONFIG_PATH = Path.home() / ".config" / "agy-gemini-bridge" / "radar_registry.json"
DEFAULT_RADAR_WORK_DIR = Path.home() / ".local" / "share" / "agy-gemini-bridge" / "radar_work"

VALID_CADENCES = frozenset(("12h", "daily", "weekly", "manual"))
VALID_PROJECTION_MODES = frozenset(("external_readonly",))
VALID_LICENSE_MODES = frozenset(("commercial_cleanroom", "commercial_pipeline", "open_source_mit"))
VALID_UNKNOWN_ACTIONS = frozenset(("REJECT", "IDEA_ONLY"))

_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_WIN_RESERVED_NAMES = frozenset((
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
))

DEFAULT_LIMITS: Dict[str, Any] = {
    "max_age_days": 14,
    "min_snr": 0.75,
    "default_expiry_days": 30,
    "max_active_cards_per_project": 20,
    "brief_max_cards": 3,
    "brief_max_tokens": 600,
}

LICENSE_POLICY_PRESETS: Dict[str, Dict[str, Any]] = {
    "commercial_cleanroom": {
        "mode": "commercial_cleanroom",
        "allow_code_spdx": ["MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Zlib"],
        "downgrade_to_idea_only_spdx": ["GPL*", "AGPL*", "LGPL*", "SSPL*", "CC-BY-NC*", "Proprietary"],
        "unknown_license_action": "REJECT",
    },
    "commercial_pipeline": {
        "mode": "commercial_pipeline",
        "allow_code_spdx": ["MIT", "Apache-2.0", "BSD-*", "ISC", "Zlib"],
        "downgrade_to_idea_only_spdx": ["CC-BY-NC*", "GPL*", "AGPL*", "Proprietary"],
        "unknown_license_action": "IDEA_ONLY",
    },
    "open_source_mit": {
        "mode": "open_source_mit",
        "allow_code_spdx": ["MIT", "Apache-2.0", "BSD-*", "ISC", "Zlib"],
        "downgrade_to_idea_only_spdx": ["GPL*", "AGPL*", "SSPL*", "CC-BY-NC*"],
        "unknown_license_action": "IDEA_ONLY",
    },
}


class RadarRegistryError(ValueError):
    """Raised on invalid registry schema, unsafe slug, or missing project/topic."""


def validate_safe_slug(value: str, *, field_name: str = "id") -> str:
    """Validate a cross-platform safe lowercase slug (no traversal or Windows device names)."""
    raw = str(value or "").strip().lower()
    if not raw or raw.endswith(".") or ".." in raw or "/" in raw or "\\" in raw or not _SAFE_SLUG_RE.match(raw):
        raise RadarRegistryError(f"Invalid {field_name}: {value!r}")
    stem = raw.split(".", 1)[0]
    if stem in _WIN_RESERVED_NAMES:
        raise RadarRegistryError(f"Reserved Windows device name not allowed for {field_name}: {value!r}")
    return raw


def resolve_radar_root(
    explicit: Optional[str] = None,
    *,
    bridge_root: Optional[Path] = None,
) -> Path:
    """Resolve out-of-repo radar_work directory without touching any target project repo."""
    if explicit and str(explicit).strip():
        return Path(str(explicit)).expanduser().resolve()
    env_root = str(os.environ.get("AGY_BRIDGE_RADAR_ROOT") or "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    if bridge_root is not None:
        return Path(bridge_root).expanduser().resolve() / "radar_work"
    env_br = str(os.environ.get("AGY_GEMINI_BRIDGE_ROOT") or os.environ.get("AGY_BRIDGE_ROOT") or "").strip()
    if env_br:
        return resolve_bridge_root(env_br) / "radar_work"
    return DEFAULT_RADAR_WORK_DIR.expanduser().resolve()


def resolve_registry_path(
    explicit: Optional[str] = None,
    *,
    radar_root: Optional[Path] = None,
    bridge_root: Optional[Path] = None,
) -> Path:
    """Locate radar_registry.json in priority order."""
    if explicit and str(explicit).strip():
        return Path(str(explicit)).expanduser().resolve()
    env_reg = str(os.environ.get("AGY_BRIDGE_RADAR_REGISTRY") or "").strip()
    if env_reg:
        return Path(env_reg).expanduser().resolve()
    if radar_root is not None:
        cand = Path(radar_root).expanduser().resolve() / "radar_registry.json"
        if cand.is_file():
            return cand
    if bridge_root is not None:
        b_cand = Path(bridge_root).expanduser().resolve() / "00_STATE" / "radar_registry.json"
        if b_cand.is_file():
            return b_cand
    if DEFAULT_RADAR_CONFIG_PATH.is_file():
        return DEFAULT_RADAR_CONFIG_PATH
    if radar_root is not None:
        return Path(radar_root).expanduser().resolve() / "radar_registry.json"
    return DEFAULT_RADAR_CONFIG_PATH


def default_registry_template() -> Dict[str, Any]:
    """Return a clean, portable multi-project Frontier Radar registry template."""
    return {
        "schema": RADAR_REGISTRY_SCHEMA,
        "defaults": dict(DEFAULT_LIMITS),
        "topics": [
            {
                "topic_id": "gpu-physics-sim",
                "cadence": "daily",
                "deep_research_threshold": 0.85,
                "sources": ["arxiv:cs.RO", "arxiv:cs.GR", "github_releases", "x_leads_degradable"],
                "public_queries": [
                    "GPU physics engine deterministic differentiable robotics sim2real",
                    "CUDA Graph reinforcement learning physics solver",
                ],
                "keywords": ["physics", "simulation", "cuda", "bullet", "articulated", "sim2real", "robotics", "ppo"],
            },
            {
                "topic_id": "realtime-pbr-3d-assets",
                "cadence": "daily",
                "deep_research_threshold": 0.85,
                "sources": ["arxiv:cs.GR", "arxiv:cs.CV", "github_releases"],
                "public_queries": [
                    "glTF PBR procedural city reconstruction 3DGS mesh watertight",
                ],
                "keywords": ["gltf", "pbr", "3dgs", "mesh", "watertight", "reconstruction", "rendering"],
            },
            {
                "topic_id": "aigc-video-cinema",
                "cadence": "weekly",
                "deep_research_threshold": 0.85,
                "sources": ["arxiv:cs.CV", "github_releases", "x_leads_degradable"],
                "public_queries": [
                    "consistent character video generation VQA storyboard pipeline",
                ],
                "keywords": ["video", "storyboard", "vqa", "character", "aigc", "diffusion"],
            },
            {
                "topic_id": "ai-browser-automation",
                "cadence": "12h",
                "deep_research_threshold": 0.85,
                "sources": ["github_releases", "arxiv:cs.SE", "arxiv:cs.AI", "x_leads_degradable"],
                "public_queries": [
                    "CDP browser automation AI agent accessibility tree Playwright Stagehand Chrome DevTools MCP",
                    "headless browser agent self-healing playbook token efficiency benchmark",
                ],
                "keywords": ["browser", "cdp", "playwright", "mcp", "dom", "accessibility", "agent", "chrome", "firefox"],
            },
            {
                "topic_id": "coding-agents-mcp",
                "cadence": "12h",
                "deep_research_threshold": 0.85,
                "sources": ["github_releases", "arxiv:cs.SE"],
                "public_queries": [
                    "MCP server agent harness context compaction deterministic verification",
                ],
                "keywords": ["mcp", "agent", "harness", "compaction", "context", "sandbox", "hook"],
            },
        ],
        "projects": [
            {
                "id": "forva",
                "repo_root": "~/forva_workspace/forva",
                "projection_mode": "external_readonly",
                "topics": ["gpu-physics-sim", "realtime-pbr-3d-assets"],
                "waves": ["F1", "F2", "F3", "F4A", "F4B", "F5"],
                "default_target_waves": ["F3", "F4B"],
                "excluded_waves": ["F1_L1_CORE", "F5_RHI"],
                "forbid_emoji": True,
                "license_policy": copy.deepcopy(LICENSE_POLICY_PRESETS["commercial_cleanroom"]),
                "hard_redlines": [
                    "L1 forva-law requires CPU -fno-fast-math -ffp-contract=off 0-ULP determinism; no GPU/TF32/BF16 in L1",
                    "C99 ABI FORVA_ABI_1.0 immutable",
                    "No host paths, no Unicode Emoji, no binary blobs in Git",
                ],
                "deny_cross_source": ["orcasim-core"],
            },
            {
                "id": "formo3d",
                "repo_root": "~/repos/formo3d",
                "projection_mode": "external_readonly",
                "topics": ["realtime-pbr-3d-assets"],
                "waves": ["M1", "M2", "M3"],
                "default_target_waves": ["M2"],
                "excluded_waves": [],
                "forbid_emoji": True,
                "license_policy": copy.deepcopy(LICENSE_POLICY_PRESETS["commercial_cleanroom"]),
                "hard_redlines": [
                    "Watertight PBR glTF cleanroom assets only",
                ],
                "deny_cross_source": ["orcasim-core"],
            },
            {
                "id": "lumenx-universe",
                "repo_root": "~/Documents/lumenx-universe",
                "projection_mode": "external_readonly",
                "topics": ["aigc-video-cinema"],
                "waves": ["Shell1", "Shell2", "Shell3", "Shell4", "Shell5"],
                "default_target_waves": ["Shell3", "Shell4"],
                "excluded_waves": [],
                "forbid_emoji": False,
                "license_policy": copy.deepcopy(LICENSE_POLICY_PRESETS["commercial_pipeline"]),
                "hard_redlines": [],
                "deny_cross_source": [],
            },
            {
                "id": "cairn-browser",
                "repo_root": "~/repos/cairn-browser",
                "projection_mode": "external_readonly",
                "topics": ["ai-browser-automation"],
                "waves": ["V3", "V3.1", "V4"],
                "default_target_waves": ["V3.1"],
                "excluded_waves": [],
                "forbid_emoji": True,
                "license_policy": copy.deepcopy(LICENSE_POLICY_PRESETS["open_source_mit"]),
                "hard_redlines": [
                    "MIT open-source cleanroom; zero CAPTCHA bypass or auth circumvention",
                ],
                "deny_cross_source": [],
            },
            {
                "id": "agy-gemini-bridge",
                "repo_root": "~/repos/agy-gemini-bridge",
                "projection_mode": "external_readonly",
                "topics": ["coding-agents-mcp"],
                "waves": ["Wave10", "Wave11"],
                "default_target_waves": ["Wave11"],
                "excluded_waves": [],
                "forbid_emoji": True,
                "license_policy": copy.deepcopy(LICENSE_POLICY_PRESETS["open_source_mit"]),
                "hard_redlines": [
                    "Pure Python 3.8+ stdlib only; 0 CJK, 0 Emoji, 0 host paths in tracked files",
                ],
                "deny_cross_source": [],
            },
        ],
    }


def _normalize_str_list(raw: Any, *, field_name: str, lower: bool = False, max_items: int = 64) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RadarRegistryError(f"{field_name} must be a JSON list")
    out: List[str] = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise RadarRegistryError(f"{field_name} entries must be strings")
        val = item.strip()
        if lower:
            val = val.lower()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
        if len(out) >= max_items:
            break
    return out


def _normalize_license_policy(raw: Any, *, project_id: str) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise RadarRegistryError(f"Project {project_id!r} missing license_policy object")
    mode = str(raw.get("mode") or "commercial_cleanroom").strip().lower()
    if mode not in VALID_LICENSE_MODES:
        raise RadarRegistryError(f"Project {project_id!r} invalid license_policy.mode: {mode!r}")
    base = copy.deepcopy(LICENSE_POLICY_PRESETS[mode])
    if "allow_code_spdx" in raw:
        base["allow_code_spdx"] = _normalize_str_list(raw.get("allow_code_spdx"), field_name=f"{project_id}.allow_code_spdx")
    if "downgrade_to_idea_only_spdx" in raw:
        base["downgrade_to_idea_only_spdx"] = _normalize_str_list(
            raw.get("downgrade_to_idea_only_spdx"),
            field_name=f"{project_id}.downgrade_to_idea_only_spdx",
        )
    if "unknown_license_action" in raw:
        act = str(raw.get("unknown_license_action") or "").strip().upper()
        if act not in VALID_UNKNOWN_ACTIONS:
            raise RadarRegistryError(f"Project {project_id!r} invalid unknown_license_action: {act!r}")
        base["unknown_license_action"] = act
    return base


def validate_registry(raw: Any) -> Dict[str, Any]:
    """Validate and normalize a Frontier Radar registry payload fail-closed."""
    if not isinstance(raw, Mapping):
        raise RadarRegistryError("Radar registry root must be a JSON object")
    schema = str(raw.get("schema") or "").strip()
    if schema != RADAR_REGISTRY_SCHEMA:
        raise RadarRegistryError(f"Unsupported radar registry schema: {schema!r} (expected {RADAR_REGISTRY_SCHEMA!r})")

    raw_defaults_in = raw.get("defaults")
    if raw_defaults_in is not None and not isinstance(raw_defaults_in, Mapping):
        raise RadarRegistryError("defaults must be a JSON object")
    raw_defaults = raw_defaults_in if isinstance(raw_defaults_in, Mapping) else {}
    defaults = dict(DEFAULT_LIMITS)
    for key, (lo, hi) in (
        ("max_age_days", (1, 90)),
        ("default_expiry_days", (1, 90)),
        ("max_active_cards_per_project", (1, 100)),
        ("brief_max_cards", (1, 3)),
        ("brief_max_tokens", (100, 600)),
    ):
        if key in raw_defaults:
            raw_v = raw_defaults[key]
            if isinstance(raw_v, bool):
                raise RadarRegistryError(f"defaults.{key} must be an integer, not bool")
            try:
                val = int(raw_v)
            except (TypeError, ValueError) as exc:
                raise RadarRegistryError(f"defaults.{key} must be an integer") from exc
            if val < lo or val > hi:
                raise RadarRegistryError(f"defaults.{key} out of allowed bounds [{lo}, {hi}]: {val}")
            defaults[key] = val
    if "min_snr" in raw_defaults:
        raw_s = raw_defaults["min_snr"]
        if isinstance(raw_s, bool):
            raise RadarRegistryError("defaults.min_snr must be a float, not bool")
        try:
            snr = float(raw_s)
        except (TypeError, ValueError) as exc:
            raise RadarRegistryError("defaults.min_snr must be a float") from exc
        if not math.isfinite(snr) or snr < 0.0 or snr > 1.0:
            raise RadarRegistryError(f"defaults.min_snr out of finite [0.0, 1.0]: {snr}")
        defaults["min_snr"] = snr

    raw_topics = raw.get("topics")
    if not isinstance(raw_topics, list) or not raw_topics:
        raise RadarRegistryError("Radar registry requires a non-empty 'topics' list")
    topics: List[Dict[str, Any]] = []
    topic_ids = set()
    for idx, t in enumerate(raw_topics):
        if not isinstance(t, Mapping):
            raise RadarRegistryError(f"topics[{idx}] must be an object")
        tid = validate_safe_slug(str(t.get("topic_id") or ""), field_name=f"topics[{idx}].topic_id")
        if tid in topic_ids:
            raise RadarRegistryError(f"Duplicate topic_id: {tid!r}")
        topic_ids.add(tid)
        cadence = str(t.get("cadence") or "daily").strip().lower()
        if cadence not in VALID_CADENCES:
            raise RadarRegistryError(f"Topic {tid!r} invalid cadence: {cadence!r}")
        try:
            dr_thresh = float(t.get("deep_research_threshold", 0.85))
        except (TypeError, ValueError) as exc:
            raise RadarRegistryError(f"Topic {tid!r} invalid deep_research_threshold") from exc
        if not math.isfinite(dr_thresh) or dr_thresh < 0.0 or dr_thresh > 1.0:
            raise RadarRegistryError(f"Topic {tid!r} deep_research_threshold out of finite [0, 1]: {dr_thresh}")
        sources = _normalize_str_list(t.get("sources"), field_name=f"topics[{tid}].sources")
        if not sources:
            raise RadarRegistryError(f"Topic {tid!r} requires at least one source")
        queries = _normalize_str_list(t.get("public_queries"), field_name=f"topics[{tid}].public_queries")
        if not queries:
            raise RadarRegistryError(f"Topic {tid!r} requires at least one public_query")
        keywords = _normalize_str_list(t.get("keywords"), field_name=f"topics[{tid}].keywords", lower=True)
        topics.append({
            "topic_id": tid,
            "cadence": cadence,
            "deep_research_threshold": dr_thresh,
            "sources": sources,
            "public_queries": queries,
            "keywords": keywords,
        })

    raw_projects = raw.get("projects")
    if not isinstance(raw_projects, list) or not raw_projects:
        raise RadarRegistryError("Radar registry requires a non-empty 'projects' list")
    projects: List[Dict[str, Any]] = []
    project_ids = set()
    for idx, p in enumerate(raw_projects):
        if not isinstance(p, Mapping):
            raise RadarRegistryError(f"projects[{idx}] must be an object")
        pid = validate_safe_slug(str(p.get("id") or ""), field_name=f"projects[{idx}].id")
        if pid in project_ids:
            raise RadarRegistryError(f"Duplicate project id: {pid!r}")
        project_ids.add(pid)
        proj_mode = str(p.get("projection_mode") or "external_readonly").strip().lower()
        if proj_mode not in VALID_PROJECTION_MODES:
            raise RadarRegistryError(f"Project {pid!r} unsupported projection_mode: {proj_mode!r}")
        p_topics = [validate_safe_slug(x, field_name=f"{pid}.topics") for x in _normalize_str_list(p.get("topics"), field_name=f"{pid}.topics")]
        if not p_topics:
            raise RadarRegistryError(f"Project {pid!r} requires at least one topic")
        unknown_topics = [x for x in p_topics if x not in topic_ids]
        if unknown_topics:
            raise RadarRegistryError(f"Project {pid!r} references unknown topics: {unknown_topics}")
        waves = _normalize_str_list(p.get("waves"), field_name=f"{pid}.waves")
        default_target_waves = _normalize_str_list(p.get("default_target_waves"), field_name=f"{pid}.default_target_waves")
        excluded_waves = _normalize_str_list(p.get("excluded_waves"), field_name=f"{pid}.excluded_waves")
        hard_redlines = _normalize_str_list(p.get("hard_redlines"), field_name=f"{pid}.hard_redlines")
        deny_cross = _normalize_str_list(p.get("deny_cross_source"), field_name=f"{pid}.deny_cross_source", lower=True)
        north_star = str(p.get("north_star") or "").strip()[:280]
        iteration_focus = _normalize_str_list(p.get("iteration_focus"), field_name=f"{pid}.iteration_focus")
        stop_doing = _normalize_str_list(p.get("stop_doing"), field_name=f"{pid}.stop_doing")
        forbid_emoji = bool(p.get("forbid_emoji", any("emoji" in r.lower() for r in hard_redlines)))
        lic_policy = _normalize_license_policy(p.get("license_policy"), project_id=pid)
        repo_root = str(p.get("repo_root") or "").strip()
        projects.append({
            "id": pid,
            "repo_root": repo_root,
            "projection_mode": proj_mode,
            "topics": p_topics,
            "waves": waves,
            "default_target_waves": default_target_waves,
            "excluded_waves": excluded_waves,
            "north_star": north_star,
            "iteration_focus": iteration_focus,
            "stop_doing": stop_doing,
            "forbid_emoji": forbid_emoji,
            "license_policy": lic_policy,
            "hard_redlines": hard_redlines,
            "deny_cross_source": deny_cross,
        })

    return {
        "schema": RADAR_REGISTRY_SCHEMA,
        "defaults": defaults,
        "topics": topics,
        "projects": projects,
    }


def load_registry(
    path: Optional[Path] = None,
    *,
    radar_root: Optional[Path] = None,
    bridge_root: Optional[Path] = None,
    allow_default_template: bool = False,
) -> Dict[str, Any]:
    """Load and validate radar_registry.json fail-closed."""
    target = Path(path).expanduser().resolve() if path is not None else resolve_registry_path(
        radar_root=radar_root, bridge_root=bridge_root
    )
    if not target.is_file():
        if allow_default_template:
            return validate_registry(default_registry_template())
        raise RadarRegistryError(f"Radar registry not found: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RadarRegistryError(f"Failed to read radar registry {target}: {exc}") from exc
    return validate_registry(raw)


def write_default_registry(path: Path, *, overwrite: bool = False) -> Path:
    """Write validated default radar_registry.json atomically."""
    target = Path(path).expanduser().resolve()
    if target.exists() and not overwrite:
        return target
    validated = validate_registry(default_registry_template())
    _atomic_write_json(target, validated, mode=0o600, dir_mode=0o700)
    return target


def get_project(registry: Mapping[str, Any], project_id: str) -> Dict[str, Any]:
    """Look up a validated project entry by id."""
    pid = validate_safe_slug(project_id, field_name="project")
    for proj in registry.get("projects") or ():
        if isinstance(proj, Mapping) and str(proj.get("id") or "").lower() == pid:
            return dict(proj)
    raise RadarRegistryError(f"Unknown radar project: {project_id!r}")


def get_topic(registry: Mapping[str, Any], topic_id: str) -> Dict[str, Any]:
    """Look up a validated topic entry by topic_id."""
    tid = validate_safe_slug(topic_id, field_name="topic_id")
    for topic in registry.get("topics") or ():
        if isinstance(topic, Mapping) and str(topic.get("topic_id") or "").lower() == tid:
            return dict(topic)
    raise RadarRegistryError(f"Unknown radar topic: {topic_id!r}")


def projects_for_topic(registry: Mapping[str, Any], topic_id: str) -> List[Dict[str, Any]]:
    """Return all registered projects subscribed to topic_id."""
    tid = validate_safe_slug(topic_id, field_name="topic_id")
    return [
        dict(p)
        for p in (registry.get("projects") or ())
        if isinstance(p, Mapping) and tid in (p.get("topics") or ())
    ]


def match_projects_for_topics(
    registry: Mapping[str, Any],
    topic_ids: Sequence[str],
    *,
    explicit_project: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Resolve target projects for one or more topic_ids, optionally filtered to one project."""
    if explicit_project:
        return [get_project(registry, explicit_project)]
    matched: List[Dict[str, Any]] = []
    seen = set()
    for raw_tid in topic_ids:
        try:
            tid = validate_safe_slug(raw_tid, field_name="topic_id")
        except RadarRegistryError:
            continue
        for proj in projects_for_topic(registry, tid):
            pid = proj["id"]
            if pid not in seen:
                seen.add(pid)
                matched.append(proj)
    return matched
