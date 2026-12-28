"""Check required project docs, local Markdown links and fenced code blocks."""

import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_DOCS = (
    "AGENTS.md",
    "README.md",
    "ci-cd-rules.md",
    "docs/architecture.md",
    "docs/contracts/cryptowatcher.market_event.v2.example.md",
    "docs/product_scope.md",
    "docs/runbooks/agent-delivery.md",
    "docs/runbooks/bounded-storage-reset.md",
    "docs/runbooks/delivery.md",
    "docs/state_contract.md",
)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)\s*$")
LINK = re.compile(r'\[([^\]\n]*)\]\((?:<([^>\n]+)>|([^\s)]+))(?:[ \t]+"[^"\n]*")?\)')
URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


def visible_markdown(content: str) -> tuple[str, bool]:
    lines = []
    fence = ""
    for line in content.splitlines():
        match = FENCE.match(line)
        if not fence:
            if match:
                fence = match[1]
            else:
                lines.append(line)
        elif match and match[1].startswith(fence) and not match[2].strip():
            fence = ""
    return "\n".join(lines), bool(fence)


def heading_anchors(content: str) -> set[str]:
    anchors: set[str] = set()
    for line in content.splitlines():
        if not (heading := HEADING.match(line)):
            continue
        title = re.sub(r"[ \t]+#+$", "", heading[1])
        title = LINK.sub(r"\1", title).lower()
        slug = "".join(
            "-" if char == " " else char
            for char in title
            if char in " _-" or unicodedata.category(char)[0] in "LMN"
        )
        anchor = slug
        suffix = 1
        while anchor in anchors:
            anchor = f"{slug}-{suffix}"
            suffix += 1
        anchors.add(anchor)
    return anchors


def main() -> int:
    failures = [f"{name}: missing required document" for name in REQUIRED_DOCS if not (ROOT / name).is_file()]
    documents = {}
    for path in sorted([*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md")]):
        content, unterminated = visible_markdown(path.read_text(encoding="utf-8"))
        documents[path.resolve()] = (content, heading_anchors(content))
        if unterminated:
            failures.append(f"{path.relative_to(ROOT)}: unterminated fence")

    for path, (content, _) in documents.items():
        name = path.relative_to(ROOT)
        for _, bracketed, bare in LINK.findall(content):
            target = bracketed or bare
            if URL_SCHEME.match(target) or target.startswith("//"):
                failures.append(f"{name}: external Markdown link")
                continue
            raw_path, _, fragment = target.partition("#")
            if raw_path:
                local_path = unquote(raw_path)
                base = ROOT if local_path.startswith("/") else path.parent
                destination = (base / local_path.lstrip("/")).resolve()
            else:
                destination = path
            if not destination.exists():
                failures.append(f"{name}: missing link {target}")
            elif fragment:
                _, anchors = documents.get(destination, ("", set()))
                if unquote(fragment) not in anchors:
                    failures.append(f"{name}: missing anchor {target}")
    print("\n".join(failures) if failures else "Canonical documentation: PASS")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
