#!/usr/bin/env python3
"""Bundle the compiled Linux ELF frontend and stdlib Python engine into one executable."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ZIP_TIMESTAMP = (2026, 1, 1, 0, 0, 0)

LINUX_MODULES: tuple[str, ...] = (
    "__init__.py",
    "__main__.py",
    "acp.py",
    "activity.py",
    "auth.py",
    "checkpoints.py",
    "control.py",
    "diffview.py",
    "economics.py",
    "engine.py",
    "herdr.py",
    "journal.py",
    "local_models.py",
    "openai_http.py",
    "projects.py",
    "providers.py",
    "repo_config.py",
    "rpc.py",
    "sessions.py",
    "specialists.py",
    "state.py",
    "tailnet.py",
    "usage.py",
    "worktrees.py",
)

PACKAGE_DATA: tuple[str, ...] = (
    "skills/brief-replies/SKILL.md",
)

ENTRYPOINT = (
    "from bridge import serve\n"
    "from wranglr.__main__ import main\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    main(native=serve)\n"
)


def _add_bytes(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    info = zipfile.ZipInfo(arcname, date_time=ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)


def build_zipapp(root: Path = ROOT) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        _add_bytes(zf, "__main__.py", ENTRYPOINT.encode("utf-8"))
        _add_bytes(zf, "bridge.py", (root / "linux/bridge.py").read_bytes())
        for name in LINUX_MODULES:
            _add_bytes(zf, f"wranglr/{name}", (root / "wranglr" / name).read_bytes())
        for rel in PACKAGE_DATA:
            _add_bytes(zf, f"wranglr/{rel}", (root / "wranglr" / rel).read_bytes())
    return buf.getvalue()


def bundle(elf_path: Path, out_path: Path, root: Path = ROOT) -> None:
    elf_bytes = elf_path.read_bytes()
    zip_bytes = build_zipapp(root)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".wranglr-bundle-", dir=out_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(elf_bytes)
            handle.write(zip_bytes)
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: bundle.py <elf-input> <executable-output>\n")
        return 2
    bundle(Path(argv[1]), Path(argv[2]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
