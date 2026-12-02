"""Read delivery policy from the trusted production revision of the caller repository."""
from dataclasses import dataclass, field
import json
from pathlib import Path

from policy import Hold


@dataclass(frozen=True)
class Settings:
    profile: str = 'versioned'
    checks: dict = field(default_factory=lambda: {'build': 'CI', 'docker': 'CI', 'conventional-commits': 'PR title'})
    production_service: str = ''
    staging_service: str = ''
    staging_url: str = ''
    retired: bool = False

    @classmethod
    def load(cls, path='.github/delivery.json'):
        data = json.loads(Path(path).read_text())
        cfg = cls(**data)
        if cfg.profile not in {'compose', 'versioned', 'web'} or not isinstance(cfg.checks, dict) or not cfg.checks:
            raise Hold('Choose a delivery profile and list the required CI jobs')
        if not all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in cfg.checks.items()):
            raise Hold('Map each required job to its workflow name')
        if cfg.staging_url and not cfg.staging_url.startswith('https://'):
            raise Hold('Use an HTTPS staging URL')
        return cfg
