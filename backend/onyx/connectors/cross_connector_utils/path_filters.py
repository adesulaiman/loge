"""Folder include and exclude filters shared by repository connectors."""

import re


def parse_path_prefixes(value: str | list[str] | None) -> list[str]:
    """Normalize comma or newline separated folder prefixes."""
    if not value:
        return []
    parts = re.split(r"[,\n]", value) if isinstance(value, str) else value
    prefixes = (p.strip().strip("/") for p in parts)
    return [p for p in prefixes if p]


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


class PathFilter:
    """Selects repository paths. A prefix matches whole path segments, and an
    excluded prefix wins over an included one."""

    def __init__(
        self, include: str | list[str] | None, exclude: str | list[str] | None
    ) -> None:
        self.include = parse_path_prefixes(include)
        self.exclude = parse_path_prefixes(exclude)

    @property
    def active(self) -> bool:
        return bool(self.include or self.exclude)

    def selects(self, path: str) -> bool:
        if any(_under(path, p) for p in self.exclude):
            return False
        return not self.include or any(_under(path, p) for p in self.include)

    def needs_directory(self, directory: str) -> bool:
        """False when nothing below `directory` can be selected."""
        if any(_under(directory, p) for p in self.exclude):
            return False
        return not self.include or any(
            _under(directory, p) or _under(p, directory) for p in self.include
        )
