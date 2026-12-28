"""Canonical documentation failures and local anchor resolution."""

import pytest

from scripts import validate_docs


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(validate_docs, "ROOT", tmp_path)
    for name in validate_docs.REQUIRED_DOCS:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {path.stem}\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "name", ["AGENTS.md", "ci-cd-rules.md", "docs/product_scope.md", "docs/runbooks/delivery.md"]
)
def test_unlinked_required_document_cannot_disappear(repo, capsys, name):
    (repo / name).unlink()

    assert validate_docs.main() == 1
    assert f"{name}: missing required document" in capsys.readouterr().out


def test_unicode_percent_encoding_and_duplicate_heading_anchors(repo, capsys):
    (repo / "README.md").write_text(
        "# Local\n"
        "[Self](#local)\n"
        "[Unicode](docs/product_scope.md#e13--компактно)\n"
        '[Wrapped title](<docs/product_scope.md#%D1%81%D1%80%D0%BE%D0%BA> "Details")\n'
        "[Duplicate](docs/product_scope.md#срок-2)\n",
        encoding="utf-8",
    )
    (repo / "docs/product_scope.md").write_text(
        "# E13 — Компактно\n## Срок\n## Срок-1\n## Срок ###\n",
        encoding="utf-8",
    )

    assert validate_docs.main() == 0
    assert capsys.readouterr().out == "Canonical documentation: PASS\n"


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("#missing", "missing anchor #missing"),
        ("docs/product_scope.md#missing", "missing anchor docs/product_scope.md#missing"),
        ("docs/unknown.md#missing", "missing link docs/unknown.md#missing"),
        ("https://example.test/", "external Markdown link"),
    ],
)
def test_invalid_markdown_link_fails(repo, capsys, target, error):
    (repo / "README.md").write_text(f"# Title\n[Symbolic]({target})\n", encoding="utf-8")

    assert validate_docs.main() == 1
    assert f"README.md: {error}" in capsys.readouterr().out


def test_heading_inside_fence_is_not_a_target_and_code_links_are_ignored(repo, capsys):
    (repo / "README.md").write_text(
        "[Outside](#example)\n````md\n# Example\n```\n[Code sample](https://example.test)\n````\n",
        encoding="utf-8",
    )

    assert validate_docs.main() == 1
    assert capsys.readouterr().out == "README.md: missing anchor #example\n"


def test_unterminated_fence_fails_even_if_another_marker_occurs(repo, capsys):
    (repo / "README.md").write_text("~~~md\n```\n# Inside\n", encoding="utf-8")

    assert validate_docs.main() == 1
    assert capsys.readouterr().out == "README.md: unterminated fence\n"
