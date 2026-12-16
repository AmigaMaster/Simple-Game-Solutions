import json
import os
import datetime
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

# Path to your solutions
SOLUTIONS_DIR = Path("solutions")
OUTPUT_JSON = Path("structure.json")
OUTPUT_SITEMAP = Path("sitemap.xml")
BASE_URL = "https://amigamaster.github.io/Simple-Game-Solutions"

# Allowed text/documentation file extensions (images and binaries will be ignored)
ALLOWED_EXTENSIONS = {".md", ".txt"}

# Files that are not walkthroughs (paths relative to SOLUTIONS_DIR, posix style)
EXCLUDED_FILES = {"Template-EN.md"}

# A solution that is changed within this time after it was added still counts as "new".
# Later changes make it "updated".
NEW_GRACE = datetime.timedelta(hours=24)


def parse_date(value: str) -> datetime.datetime | None:
    """Parse an ISO 8601 date and convert it to UTC (dates without a time zone count as UTC)."""
    try:
        dt = datetime.datetime.fromisoformat(value.strip())
    except (ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def format_date(dt: datetime.datetime) -> str:
    """One uniform format for all dates: UTC, whole seconds (Git and file system dates look the same)."""
    return dt.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat()


def get_last_modified_dates(solutions_dir: Path) -> dict[str, str]:
    """Date of the latest commit per file, read from the Git history in a single pass.

    The newest date per path wins (commit dates are not guaranteed to be in order).
    Returns an empty dict if the history is not available (no Git).
    """
    try:
        output = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--name-only",
             "--format=%x01%cI", "--", str(solutions_dir)],
            capture_output=True, text=True, check=True, encoding="utf-8"
        ).stdout
    except Exception:
        return {}

    latest: dict[str, datetime.datetime] = {}
    date = None
    for line in output.splitlines():
        if line.startswith("\x01"):
            date = parse_date(line[1:])
            continue
        if date is None or not line.strip():
            continue
        if line not in latest or date > latest[line]:
            latest[line] = date
    return {path: format_date(dt) for path, dt in latest.items()}


def get_last_modified(file_path: Path, git_dates: dict[str, str]) -> str:
    """Latest modified date from the Git history (pre-read), otherwise from the file system."""
    date_str = git_dates.get(file_path.as_posix())
    if date_str:
        return date_str

    mtime = datetime.datetime.fromtimestamp(file_path.stat().st_mtime, datetime.timezone.utc)
    return format_date(mtime)


def get_creation_dates(solutions_dir: Path) -> dict[str, str]:
    """Date each solution was added to the repository, read from the Git history in a single pass.

    Renames are followed (a renamed solution keeps its original date). A solution that was deleted and added
    again counts from the new date. Returns an empty dict if the history is not available (no Git, shallow clone).
    """
    try:
        shallow = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            capture_output=True, text=True, check=True, encoding="utf-8"
        ).stdout.strip()
        if shallow == "true":
            print(
                "::warning::Shallow clone: creation dates are unavailable, 'new' and 'updated' cannot be told apart."
                " Use fetch-depth: 0 in the checkout step.",
                file=sys.stderr
            )
            return {}
        output = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "--reverse", "--name-status", "-M",
             "--format=%x01%cI", "--", str(solutions_dir)],
            capture_output=True, text=True, check=True, encoding="utf-8"
        ).stdout
    except Exception:
        return {}

    created: dict[str, str] = {}
    date = None
    for line in output.splitlines():
        if line.startswith("\x01"):
            parsed = parse_date(line[1:])
            date = format_date(parsed) if parsed else None
            continue
        if date is None or not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0][:1]
        if status == "A" and len(parts) >= 2:
            created[parts[1]] = date
        elif status in ("R", "C") and len(parts) >= 3:
            old_path, new_path = parts[1], parts[2]
            created[new_path] = created.get(old_path, date)
            if status == "R":
                created.pop(old_path, None)
        elif status == "D" and len(parts) >= 2:
            created.pop(parts[1], None)
    return created


def classify_change(created: str, last_modified: str) -> str | None:
    """'new' if the latest change is (practically) the creation, 'updated' if the solution was changed later.

    Returns None if the dates cannot be read or contradict each other (change before creation).
    """
    created_dt = parse_date(created)
    modified_dt = parse_date(last_modified)
    if created_dt is None or modified_dt is None:
        return None
    delta = modified_dt - created_dt
    if delta < datetime.timedelta(0):
        return None
    return "new" if delta <= NEW_GRACE else "updated"


def analyze_file(file_path: Path) -> tuple[int, int]:
    """Read file content and calculate number of words and actions (- )."""
    try:
        content = file_path.read_text(encoding="utf-8")
        words = len(content.split())
        actions = sum(1 for line in content.splitlines() if line.strip().startswith("- "))
        return words, actions
    except Exception as exc:
        # Do not hide unreadable files (e.g. wrong encoding): show a warning in the Actions log
        print(f"::warning file={file_path.as_posix()}::Could not analyze file: {exc}", file=sys.stderr)
        return 0, 0


def scan_directory(path: Path, sitemap_entries: list, created_dates: dict,
                   modified_dates: dict) -> tuple[dict, int, int, int]:
    """Recursive function to build the directory structure and collect sitemap entries."""
    tree = {"name": path.name, "type": "directory", "children": []}
    total_files = 0
    total_words = 0
    total_actions = 0

    # Sort for consistent order (the exact name as last key, so names that differ only in case keep a fixed order)
    items = sorted(path.iterdir(), key=lambda x: (not x.is_dir(), x.name.casefold(), x.name))

    for item in items:
        if item.name.startswith("."):
            continue  # Ignore hidden files/folders

        if item.is_symlink():
            # Never follow links: they could point to files outside the repository or loop back into it
            print(f"::warning file={item.as_posix()}::Symbolic link ignored.", file=sys.stderr)
            continue

        if item.is_dir():
            sub_tree, sub_files, sub_words, sub_actions = scan_directory(
                item, sitemap_entries, created_dates, modified_dates
            )
            if sub_tree["children"]:
                tree["children"].append(sub_tree)
                total_files += sub_files
                total_words += sub_words
                total_actions += sub_actions
                
        elif item.is_file() and item.suffix.lower() in ALLOWED_EXTENSIONS:
            rel_path = item.relative_to(SOLUTIONS_DIR).as_posix()
            if rel_path in EXCLUDED_FILES:
                continue
            last_mod = get_last_modified(item, modified_dates)
            words, actions = analyze_file(item)
            
            entry = {
                "name": item.stem,
                "type": "file",
                "path": rel_path,
                "last_modified": last_mod,
            }
            # "created" = when the solution was added, "status" = "new" (never changed since) or "updated"
            created = created_dates.get(item.as_posix())
            if created:
                entry["created"] = created
                status = classify_change(created, last_mod)
                if status:
                    entry["status"] = status
                else:
                    print(
                        f"::warning file={item.as_posix()}::Creation and modification dates are inconsistent,"
                        " status omitted.",
                        file=sys.stderr
                    )
            entry["words"] = words
            entry["actions"] = actions
            tree["children"].append(entry)
            
            # The web app opens solutions via ?file=<path> (same URL format as the app's share links).
            # There are no static .html pages, so the sitemap must not point to them.
            sitemap_entries.append({
                "loc": f"{BASE_URL}/?file={quote(rel_path, safe='')}",
                "lastmod": last_mod
            })
            total_files += 1
            total_words += words
            total_actions += actions
            
    return tree, total_files, total_words, total_actions


def newest_lastmod(entries: list) -> str | None:
    """Newest lastmod of all entries (deterministic, so sitemap.xml only changes when content changes).

    Returns None without entries: lastmod is optional in a sitemap, and the current time would change every run.
    """
    newest = None
    for entry in entries:
        dt = parse_date(entry["lastmod"])
        if dt is not None and (newest is None or dt > newest[0]):
            newest = (dt, entry["lastmod"])
    return newest[1] if newest else None


def write_text_atomic(path: Path, content: str) -> None:
    """Write via a temporary file and replace the target at the end, so an abort never leaves a broken file."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def main():
    if not SOLUTIONS_DIR.exists():
        print(
            f"Folder {SOLUTIONS_DIR} not found. Please create the directory"
            " structure.",
            file=sys.stderr
        )
        sys.exit(1)  # fail the workflow instead of deploying an incomplete site

    sitemap_entries = []
    created_dates = get_creation_dates(SOLUTIONS_DIR)
    modified_dates = get_last_modified_dates(SOLUTIONS_DIR)
    if not modified_dates:
        print(
            "::warning::Git history not available: file system dates are used for 'last_modified'.",
            file=sys.stderr
        )
    data, total_files, total_words, total_actions = scan_directory(
        SOLUTIONS_DIR, sitemap_entries, created_dates, modified_dates
    )

    output_data = {
        "stats": {
            "total_files": total_files,
            "total_words": total_words,
            "total_actions": total_actions
        },
        "name": data["name"],
        "type": data["type"],
        "children": data["children"]
    }
    json_text = json.dumps(output_data, ensure_ascii=False, indent=2)

    # Build sitemap.xml
    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:schemaLocation="http://www.sitemaps.org/schemas/sitemap/0.9 '
        'http://www.sitemaps.org/schemas/sitemap/0.9/sitemap.xsd" '
        'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    ]

    # Add root index page entry
    xml_lines.append("  <url>")
    xml_lines.append(f"    <loc>{xml_escape(BASE_URL + '/')}</loc>")
    root_lastmod = newest_lastmod(sitemap_entries)
    if root_lastmod:
        xml_lines.append(f"    <lastmod>{root_lastmod}</lastmod>")
    xml_lines.append("  </url>")

    # Sort entries alphabetically by URL location for clean output
    sitemap_entries = sorted(sitemap_entries, key=lambda x: x["loc"])

    for entry in sitemap_entries:
        xml_lines.append("  <url>")
        xml_lines.append(f"    <loc>{xml_escape(entry['loc'])}</loc>")
        xml_lines.append(f"    <lastmod>{entry['lastmod']}</lastmod>")
        xml_lines.append("  </url>")

    xml_lines.append("</urlset>")
    xml_text = "\n".join(xml_lines) + "\n"

    # Write both files only after everything was built successfully (each one atomically)
    write_text_atomic(OUTPUT_JSON, json_text)
    print(f"Structure successfully written to {OUTPUT_JSON}.")

    write_text_atomic(OUTPUT_SITEMAP, xml_text)
    print(f"Sitemap successfully written to {OUTPUT_SITEMAP}.")


if __name__ == "__main__":
    main()
