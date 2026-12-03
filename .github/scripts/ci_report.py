"""Turn a pytest JUnit XML file into GitHub annotations and a step summary.

Usage: python ci_report.py JUNIT_XML LABEL
Never fails the job itself (pytest's exit code does that); it only makes
failures easy to find without opening the raw log.
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET


def main() -> None:
    path, label = sys.argv[1], sys.argv[2]
    try:
        root = ET.parse(path).getroot()  # noqa: S314 - our own pytest output
    except (OSError, ET.ParseError) as exc:
        print(
            f"::error::{label}: no readable JUnit report ({exc}); pytest probably crashed or hung"
        )
        return
    total = failed = skipped = 0
    bad: list[tuple[str, str, str]] = []
    skips: list[tuple[str, str]] = []
    for case in root.iter("testcase"):
        total += 1
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        for tag in ("failure", "error"):
            node = case.find(tag)
            if node is not None:
                failed += 1
                bad.append((name, node.get("message", "")[:300], (node.text or "")[-1500:]))
        node = case.find("skipped")
        if node is not None:
            skipped += 1
            skips.append((name, node.get("message", "")))
    for name, message, _detail in bad:
        one_line = message.replace("\r", " ").replace("\n", " ").replace("%", "%25")
        print(f"::error title={label}: {name}::{one_line}")
    lines = [
        f"### {label}",
        "",
        f"{total - failed - skipped} passed, {failed} failed, {skipped} skipped",
        "",
    ]
    if bad:
        lines.append("<details open><summary>Failures</summary>\n")
        for name, message, detail in bad:
            lines += [f"**{name}**", "", "```", message, detail, "```", ""]
        lines.append("</details>\n")
    if skips:
        lines.append("<details><summary>Skipped (with reasons)</summary>\n")
        lines += [f"- `{n}`: {m}" for n, m in skips]
        lines.append("\n</details>\n")
    text = "\n".join(lines) + "\n"
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
