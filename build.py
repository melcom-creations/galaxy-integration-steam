"""Build the ZIP archive that is extracted into Galaxy's plugins\\installed folder."""
import json
import pathlib
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent


def build() -> pathlib.Path:
    manifest = json.loads((ROOT / "src" / "manifest.json").read_text())
    folder = f"{manifest['platform']}_{manifest['guid']}"
    archive_path = ROOT / "build" / f"galaxy-steam-plugin-v{manifest['version']}.zip"
    archive_path.parent.mkdir(exist_ok=True)

    files = {path: path.relative_to(ROOT / "src") for path in sorted((ROOT / "src").rglob("*"))}
    files.update({ROOT / name: name for name in ("README.md", "CHANGELOG.md", "LICENSE")})
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, name in files.items():
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, f"{folder}/{pathlib.PurePath(name).as_posix()}")
    return archive_path


if __name__ == "__main__":
    print(build())
