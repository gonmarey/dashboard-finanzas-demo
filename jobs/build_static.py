"""Build the static online demo in docs/ (served by GitHub Pages): the page in static mode, the
demo snapshot and the icon font. Refuses to run on anything but the synthetic demo data.

  uv run python generate_demo_data.py && uv run python -m jobs.build_static
"""

import json
import shutil

from app import local_page
from core.paths import ROOT, is_demo
from jobs import export_mobile

DOCS = ROOT / "docs"


def main() -> int:
    if not is_demo():
        raise SystemExit("FINANZAS_DATA_DIR is set: the online demo is built only from demo_data/.")
    data = export_mobile.build()
    DOCS.mkdir(exist_ok=True)
    (DOCS / "fonts").mkdir(exist_ok=True)
    (DOCS / "index.html").write_bytes(local_page.page(static=True))
    (DOCS / "snapshot.json").write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1), encoding="utf-8"
    )
    shutil.copyfile(local_page.FONT, DOCS / "fonts" / "material-symbols.woff2")
    (DOCS / ".nojekyll").write_text("")  # serve the files as they are
    print(
        f"{DOCS} ready ({len(data['movements'])} movements, net worth {data['net_worth']:,.0f} €)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
