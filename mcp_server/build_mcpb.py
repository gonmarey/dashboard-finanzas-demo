"""Pack the extension: mcp_server/ → dist/finanzas-dashboard.mcpb (a zip with manifest.json at
its root, like `mcpb pack`). Only the listed files go in, plus the synthetic demo data file
(demo_data/mcp/finanzas.json → data/finanzas.json) so the extension works out of the box. Never
real data: the bundled file always comes from the repository's demo_data/ folder.

  uv run python mcp_server/build_mcpb.py
"""

import json
import struct
import sys
import zipfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE.parent / "dist"
FILES = ("manifest.json", "server/main.py", "icon.png")
DEMO_DATA = HERE.parent / "demo_data" / "mcp" / "finanzas.json"


def icon(size: int = 256) -> bytes:
    """A plain PNG (stdlib only): three rising bars on a green rounded square."""
    bg, fg, r = (21, 128, 92), (255, 255, 255), size // 5
    bars = [(0.22, 0.36, 0.60), (0.42, 0.56, 0.45), (0.62, 0.76, 0.28)]  # x0, x1, top (0-1)
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            cx = min(max(x, r), size - 1 - r)
            cy = min(max(y, r), size - 1 - r)
            inside = (x - cx) ** 2 + (y - cy) ** 2 <= r * r
            bar = any(a * size <= x < b * size and t * size <= y < 0.78 * size for a, b, t in bars)
            row += bytes((*(fg if bar else bg), 255)) if inside else bytes((0, 0, 0, 0))
        rows.append(bytes(row))

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    head = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )


def main() -> int:
    if not (HERE / "icon.png").exists():
        (HERE / "icon.png").write_bytes(icon())
    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    DIST.mkdir(exist_ok=True)
    out = DIST / f"{manifest['name']}-{manifest['version']}.mcpb"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in FILES:
            z.write(HERE / name, name)
        if DEMO_DATA.exists():
            z.write(DEMO_DATA, "data/finanzas.json")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
