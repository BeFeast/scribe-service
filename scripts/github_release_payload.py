"""Read a changelog on stdin and emit the GitHub release payload for one tag."""

import argparse
import json
import re
import sys

RELEASE_HEADING = re.compile(r"## \[(?P<tag>v[^\]]+)\] - \d{4}-\d{2}-\d{2}[ \t]*")
SECTION_HEADING = re.compile(r"##[ \t]+")


def release_body(changelog: str, tag: str) -> str:
    lines = changelog.splitlines()
    for index, line in enumerate(lines):
        heading = RELEASE_HEADING.fullmatch(line)
        if heading is not None and heading["tag"] == tag:
            start = index + 1
            end = next((offset for offset in range(start, len(lines)) if SECTION_HEADING.match(lines[offset])), len(lines))
            return "\n".join(lines[start:end]).strip("\n")
    raise ValueError(f"No changelog section for {tag}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    args = parser.parse_args()
    try:
        body = release_body(sys.stdin.read(), args.tag)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps({"tag_name": args.tag, "name": args.tag, "body": body}))


if __name__ == "__main__":
    main()
