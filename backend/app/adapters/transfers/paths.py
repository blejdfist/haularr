"""Where a source's file is on the transfer server."""

from __future__ import annotations


def resolve_remote_path(
    remote_base: str, relpath: str, path_mappings: list[dict[str, str]] | None = None
) -> str:
    """Apply path mappings to convert a source path to the server-visible path."""
    for mapping in path_mappings or []:
        source_prefix = mapping.get("source_prefix", "")
        if remote_base.startswith(source_prefix):
            mapped = remote_base[len(source_prefix) :].lstrip("/")
            prefix = mapping.get("remote_prefix", "").rstrip("/")
            return f"{prefix}/{mapped}/{relpath}".replace("//", "/")
    # Fallback: join base and relpath
    return f"{remote_base.rstrip('/')}/{relpath}".replace("//", "/")
