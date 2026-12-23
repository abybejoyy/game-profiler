"""Print (or, with --update, refresh in docs/OUTPUTS.md) the column lists taken from the code.

Usage: python3 docs/gen_columns.py [--update]
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from game_profiler import aggregate, classifier, corroborate, model  # noqa: E402

BEGIN, END = "<!-- BEGIN GENERATED COLUMNS -->", "<!-- END GENERATED COLUMNS -->"


def block() -> str:
    def lst(title, items):
        return "**%s** (%d)\n\n`%s`\n" % (title, len(items), "`, `".join(items))
    parts = [
        lst("game_summary.csv / summary in game_summary.json: SUMMARY_COLUMNS", aggregate.SUMMARY_COLUMNS),
        lst("file_classes.csv: CLASS_COLUMNS", aggregate.CLASS_COLUMNS),
        lst("asset_inventory.csv: ASSET_COLUMNS", aggregate.ASSET_COLUMNS),
        lst("corroboration.csv: corroborate.COLUMNS", corroborate.COLUMNS),
        lst("Ranking columns (blanked when comparison_ok is false): RANKING_COLUMNS", aggregate.RANKING_COLUMNS),
        lst("Classes: classifier.CLASSES", classifier.CLASSES),
        lst("Reason codes: model.NULL_REASONS", sorted(model.NULL_REASONS)),
        lst("Integrity allowlist: aggregate.OUTPUT_FILES", aggregate.OUTPUT_FILES),
    ]
    return "\n".join(parts)


def main() -> int:
    text = block()
    if "--update" not in sys.argv:
        print(text)
        return 0
    path = os.path.join(HERE, "OUTPUTS.md")
    with open(path, encoding="utf-8") as fh:
        doc = fh.read()
    if BEGIN not in doc or END not in doc:
        print("markers missing in OUTPUTS.md", file=sys.stderr)
        return 1
    head, rest = doc.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(head + BEGIN + "\n\n" + text + "\n" + END + tail)
    return 0


if __name__ == "__main__":
    sys.exit(main())
