"""Cleanup / sanitizer safety regressions."""

from __future__ import annotations

import pytest
from app.processing.cleanup import (
    _is_safe_to_delete,
    cleanup_path_a,
    cleanup_path_b,
    sanitize_dirname,
)


@pytest.mark.parametrize("name", ["", "...", "???", "*", " . ", "..", "."])
def test_sanitize_never_empty_or_dots(name):
    out = sanitize_dirname(name)
    assert out and out.strip(". ") and out not in (".", "..")
    assert out == sanitize_dirname(name)  # deterministic


def test_cleanup_refuses_root_and_keeps_siblings(tmp_path):
    root = tmp_path / "A"
    (root / "other").mkdir(parents=True)
    (root / "other" / "f.mkv").write_text("x")
    assert cleanup_path_a.inline(str(root), "...", "j").cleaned_path_a != str(root)
    assert (root / "other" / "f.mkv").exists()
    cleanup_path_b.inline(str(root), "???", "j", True, True)
    assert (root / "other" / "f.mkv").exists()


def test_is_safe_to_delete_rejects_root_and_sibling_prefix(tmp_path):
    root = tmp_path / "Rel"
    sibling = tmp_path / "Rel.x"
    root.mkdir()
    sibling.mkdir()
    assert not _is_safe_to_delete(root, [str(root)])
    assert not _is_safe_to_delete(sibling, [str(root)])
    assert _is_safe_to_delete(root / "item", [str(root)])
