"""Files read by the Marketplace (formerly HACS), and version consistency."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).parents[1]
MANIFEST = json.loads((ROOT / "custom_components/marstek_local_api/manifest.json").read_text())


def test_changelog_starts_with_the_version_of_the_manifest():
    first = re.search(r"^## \[([^\]]+)\]", (ROOT / "CHANGELOG.md").read_text(), re.MULTILINE)
    assert first.group(1) == MANIFEST["version"]


def test_marketplace_files():
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert hacs["name"] == MANIFEST["name"]
    assert MANIFEST.keys() >= {"codeowners", "documentation", "domain", "issue_tracker", "name", "version"}
    assert [path.name for path in (ROOT / "custom_components").iterdir() if path.is_dir()
            and path.name != "__pycache__"] == [MANIFEST["domain"]]
    assert (ROOT / "README.md").is_file()
