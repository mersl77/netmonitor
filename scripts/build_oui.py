"""Sestaví src/netmonitor/resources/oui/oui.tsv.gz z registru IEEE MA-L (https://standards-oui.ieee.org/oui/oui.csv).

    python scripts/build_oui.py cesta/k/oui.csv

Názvy se zkracují o právní formy (Inc., Co., Ltd., GmbH…), aby se vešly do tabulky skenování sítě.
"""
from __future__ import annotations

import csv
import gzip
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "netmonitor" / "resources" / "oui" / "oui.tsv.gz"
SUFFIX = re.compile(r"[,.\s]+(inc|incorporated|corp|corporation|co|company|ltd|limited|llc|l\.l\.c|gmbh|ag|"
                    r"s\.?a|s\.?r\.?o|a\.?s|b\.?v|n\.?v|oy|ab|as|spa|s\.?p\.?a|plc|pty|pte|kg|sas|sarl|srl|"
                    r"technology|technologies|tech|electronics|international|holdings|group)\.?$", re.I)


def short(name: str) -> str:
    name = " ".join(name.replace("\t", " ").split())
    for _ in range(4):
        stripped = SUFFIX.sub("", name).strip(" ,.")
        if stripped == name or len(stripped) < 3:
            break
        name = stripped
    return name[:40]


def main(src: str) -> None:
    rows: dict[str, str] = {}
    with open(src, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("Registry") == "MA-L" and re.fullmatch(r"[0-9A-F]{6}", row["Assignment"]):
                rows[row["Assignment"]] = short(row["Organization Name"])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(f"{k}\t{v}\n" for k, v in sorted(rows.items())).encode("utf-8")
    with gzip.GzipFile(OUT, "wb", mtime=0) as f:      # mtime=0: stejný vstup = stejný soubor
        f.write(data)
    print(f"{len(rows)} výrobců → {OUT} ({OUT.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main(sys.argv[1])
