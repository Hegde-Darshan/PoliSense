"""Preview the CP437 mojibake fix on policy_documents.raw_text. READ-ONLY: nothing is written to the DB.

UTF-8 punctuation was decoded as CP437 somewhere upstream ("–" -> "ΓÇô", "’" -> "ΓÇÖ").
Re-encoding each non-ASCII run as CP437 and decoding it as UTF-8 reverses that exactly.

    venv/Scripts/python.exe -X utf8 -m evals.encoding_fix_preview            # docs 21 and 22
    venv/Scripts/python.exe -X utf8 -m evals.encoding_fix_preview 13 7       # any doc_ids
"""
import re
import sys
from collections import Counter
from pathlib import Path

NON_ASCII_RUN = re.compile(r"[^\x00-\x7f]+")  # mojibake bytes are all >= 0x80, so a run never includes ASCII
OUT_DIR = Path(__file__).parent / "results" / "encoding_preview"


def fix_mojibake(text: str) -> tuple[str, Counter]:
    """Return (fixed text, Counter of 'bad -> good' replacements). Runs that aren't mojibake are left as they are."""
    changes = Counter()

    def _fix(m):
        bad = m.group(0)
        try:
            good = bad.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return bad  # real non-ASCII text (e.g. ₹, é), not mojibake
        if good != bad:
            changes[f"{bad} -> {good}"] += 1
        return good

    return NON_ASCII_RUN.sub(_fix, text), changes


def _selftest():
    assert fix_mojibake("Policy 2024 ΓÇô 2029")[0] == "Policy 2024 – 2029"
    assert fix_mojibake("KarnatakaΓÇÖs growth")[0] == "Karnataka’s growth"
    assert fix_mojibake("ΓÇÿAΓÇÖ")[0] == "‘A’"
    assert fix_mojibake("Rs ₹10 café")[0] == "Rs ₹10 café"  # genuine Unicode untouched
    assert fix_mojibake("plain ascii")[0] == "plain ascii"


def main(doc_ids: list[int]) -> None:
    from polisense_core.utils.postgres_utils import get_connection

    conn = get_connection()
    conn.set_session(readonly=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT doc_id, parent_policy_name, raw_text FROM policy_documents WHERE doc_id = ANY(%s) ORDER BY doc_id",
            (doc_ids,),
        )
        rows = cur.fetchall()
    conn.close()

    for doc_id, parent, raw in rows:
        raw = raw or ""
        fixed, changes = fix_mojibake(raw)
        fixed_parent, _ = fix_mojibake(parent)
        print("=" * 80)
        print(f"doc {doc_id}: {parent}")
        print(f"   name fixed -> {fixed_parent}")
        print(f"   chars {len(raw)} -> {len(fixed)} | 'ΓÇ' before={raw.count('ΓÇ')} after={fixed.count('ΓÇ')}")
        print("   replacements:")
        for change, n in changes.most_common():
            print(f"      {n:>4}x  {change}")
        print("   samples (before | after):")
        for m in list(re.finditer("ΓÇ", raw))[:3]:
            before = raw[max(0, m.start() - 40): m.end() + 40].replace("\n", " ")
            print(f"      - {before}")
            print(f"      + {fix_mojibake(before)[0]}")
        (OUT_DIR / f"doc_{doc_id}_before.txt").write_text(raw, encoding="utf-8")
        (OUT_DIR / f"doc_{doc_id}_after.txt").write_text(fixed, encoding="utf-8")
    print(f"\nFull before/after text written to {OUT_DIR}")


if __name__ == "__main__":
    _selftest()
    main([int(a) for a in sys.argv[1:]] or [21, 22])
