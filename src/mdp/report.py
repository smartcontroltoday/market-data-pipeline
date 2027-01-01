"""Quality report as JSON and as one self-contained HTML file."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
from jinja2 import Environment, PackageLoader, StrictUndefined

from mdp import __version__
from mdp.files import atomic_write_text
from mdp.quality import CHECKS, Issue, QualityConfig, Severity


@dataclass(frozen=True)
class SeriesReport:
    """Findings for one series."""

    dataset: str
    timeframe: str
    symbol: str
    rows: int
    first_ts: str | None
    last_ts: str | None
    issues: list[Issue]

    @classmethod
    def create(
        cls, dataset: str, timeframe: str, symbol: str, bars: pd.DataFrame, issues: list[Issue]
    ) -> SeriesReport:
        first = last = None
        if len(bars):
            first, last = (_iso(bars["ts"].min()), _iso(bars["ts"].max()))
        return cls(dataset, timeframe, symbol, len(bars), first, last, issues)

    @property
    def status(self) -> str:
        severities = {issue.severity for issue in self.issues}
        for severity in (Severity.ERROR, Severity.WARNING):
            if severity in severities:
                return severity.value
        return "ok"

    def issue(self, check: str) -> Issue | None:
        return next((issue for issue in self.issues if issue.check == check), None)


@dataclass(frozen=True)
class QualityReport:
    """Findings for all checked series plus the settings that produced them."""

    generated_at: datetime
    config: QualityConfig
    series: list[SeriesReport]

    def count(self, status: str) -> int:
        return sum(item.status == status for item in self.series)

    def to_dict(self) -> dict[str, object]:
        return {
            "report_version": 1,
            "mdp_version": __version__,
            "generated_at": _iso(self.generated_at),
            "config": asdict(self.config),
            "summary": {name: self.count(name) for name in ("ok", "warning", "error")},
            "series": [{**asdict(item), "status": item.status} for item in self.series],
        }

    def to_html(self) -> str:
        environment = Environment(
            loader=PackageLoader("mdp"), autoescape=True, undefined=StrictUndefined
        )
        return environment.get_template("quality.html").render(
            report=self, generated_at=_iso(self.generated_at), checks=CHECKS, version=__version__
        )

    def write(self, directory: Path) -> tuple[Path, Path]:
        """Write quality.json and quality.html."""
        json_path, html_path = directory / "quality.json", directory / "quality.html"
        atomic_write_text(json_path, json.dumps(self.to_dict(), indent=2) + "\n")
        atomic_write_text(html_path, self.to_html())
        return json_path, html_path


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
