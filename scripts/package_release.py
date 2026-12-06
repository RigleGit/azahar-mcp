"""Bundle the compiled smoke probe and agent skill alongside uv build outputs."""

import argparse
import hashlib
import tarfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path)
    args = parser.parse_args()
    dist = args.dist
    wheel, = dist.glob("*.whl")
    source, = dist.glob("*.tar.gz")
    version = wheel.name.split("-")[1]
    with tarfile.open(source) as archive:
        members = {name.split("/", 1)[-1] for name in archive.getnames()}
        assert "examples/smoke/main.c" in members
        assert not any(name.startswith("d1/") for name in members)
    with ZipFile(wheel) as archive:
        assert any(name.endswith("/skills/azahar-mcp-testing/SKILL.md") for name in archive.namelist())

    smoke = dist / f"azahar-mcp-smoke-{version}.zip"
    with ZipFile(smoke, "w", compression=ZIP_DEFLATED) as archive:
        for filename in ("smoke.3dsx", "smoke.elf", "scenario.yaml", "native.yaml", "state.yaml",
                         "movie.yaml", "profile.yaml"):
            archive.write(ROOT / "examples/smoke" / filename, filename)
        archive.write(ROOT / "LICENSE", "LICENSE")
    skill = dist / f"azahar-mcp-skill-{version}.zip"
    with ZipFile(skill, "w", compression=ZIP_DEFLATED) as archive:
        archive.write(ROOT / "skills/azahar-mcp-testing/SKILL.md", "azahar-mcp-testing/SKILL.md")

    paths = sorted([wheel, source, smoke, skill])
    (dist / "SHA256SUMS").write_text(
        "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in paths),
        encoding="ascii",
    )


if __name__ == "__main__":
    main()
