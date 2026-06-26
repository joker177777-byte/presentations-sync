import argparse
import hashlib
import json
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from build_xml_presentation import (
    BASE_DIR,
    FEED_URL,
    LOGO_PATH,
    TEMPLATE_PATH,
    build_html,
    fetch_feed,
    parse_feed_ad,
    public_id_from_xml_id,
    text_of,
)

DISCOVERABLE_PUBLIC_ID_RE = re.compile(r"(?:^|[-_])(\d{6,})(?:[-_]|$)")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def render_signature() -> str:
    digest = hashlib.sha256()
    for path in (BASE_DIR / "build_xml_presentation.py", TEMPLATE_PATH, LOGO_PATH):
        digest.update(path.name.encode("utf-8"))
        digest.update(file_sha256(path).encode("ascii"))
    return digest.hexdigest()


def ad_signature(ad: ET.Element, renderer_signature: str) -> str:
    digest = hashlib.sha256()
    digest.update(renderer_signature.encode("ascii"))
    digest.update(ET.tostring(ad, encoding="utf-8"))
    return digest.hexdigest()


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_path(base_dir: Path, raw_path: str | None, fallback_name: str) -> Path:
    if raw_path:
        path = Path(raw_path)
        if not path.is_absolute():
            path = (base_dir / path).resolve()
        return path
    return (base_dir / fallback_name).resolve()


def load_config(path: Path) -> tuple[dict, Path, Path]:
    config = json.loads(path.read_text(encoding="utf-8"))
    config_dir = path.resolve().parent
    output_root = resolve_path(config_dir, config.get("output_root"), "generated")
    state_file = resolve_path(config_dir, config.get("state_file"), "sync_state.json")
    return config, output_root, state_file


def ensure_output(output_root: Path, output_dir: str, html_content: str) -> Path:
    target_dir = output_root / output_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    presentation_path = target_dir / "presentation.html"
    presentation_path.write_text(html_content, encoding="utf-8")
    shutil.copyfile(presentation_path, target_dir / "index.html")
    shutil.copyfile(LOGO_PATH, target_dir / LOGO_PATH.name)
    return target_dir


def build_feed_index(feed_bytes: bytes) -> tuple[set[str], set[str]]:
    root = ET.fromstring(feed_bytes)
    ads = root.findall("Ad")
    if not ads:
        raise ValueError("В XML-фиде не найдено ни одного объявления.")

    xml_ids: set[str] = set()
    public_ids: set[str] = set()
    for ad in ads:
        xml_id = text_of(ad, "Id")
        if not xml_id:
            continue
        xml_ids.add(xml_id)
        public_ids.add(public_id_from_xml_id(xml_id))
    return xml_ids, public_ids


def output_dir_candidates(output_dir: str) -> list[str]:
    candidates: list[str] = []
    if output_dir.isdigit():
        candidates.append(output_dir)

    for match in DISCOVERABLE_PUBLIC_ID_RE.finditer(output_dir):
        candidate = match.group(1)
        if candidate not in candidates:
            candidates.append(candidate)

    return candidates


def discover_entries(
    *,
    output_root: Path,
    configured_entries: list[dict],
    xml_ids: set[str],
    public_ids: set[str],
) -> list[dict]:
    if not output_root.exists():
        return []

    configured_outputs = {
        str(entry.get("output_dir") or entry["ad_id"])
        for entry in configured_entries
    }
    discovered: list[dict] = []

    for path in sorted(output_root.iterdir(), key=lambda item: item.name):
        if not path.is_dir():
            continue

        output_dir = path.name
        if output_dir in configured_outputs:
            continue

        for candidate in output_dir_candidates(output_dir):
            if candidate in public_ids or candidate in xml_ids:
                discovered.append(
                    {
                        "ad_id": candidate,
                        "output_dir": output_dir,
                        "discovered": True,
                    }
                )
                break

    return discovered


def iter_entries(entries: list[dict], selected: set[str] | None) -> list[dict]:
    if not selected:
        return entries
    filtered: list[dict] = []
    for entry in entries:
        ad_id = str(entry["ad_id"])
        output_dir = str(entry.get("output_dir") or ad_id)
        if ad_id in selected or output_dir in selected:
            filtered.append(entry)
    return filtered


def sync_presentations(
    *,
    config_path: Path,
    feed_url: str,
    feed_file: Path | None,
    output_root_override: Path | None,
    state_file_override: Path | None,
    selected: set[str] | None,
    force: bool,
) -> int:
    config, output_root, state_file = load_config(config_path)
    output_root = output_root_override or output_root
    state_file = state_file_override or state_file
    state = load_json(state_file, {"entries": {}})

    if feed_file:
        feed_bytes = feed_file.read_bytes()
        feed_source = str(feed_file)
    else:
        feed_bytes = fetch_feed(feed_url)
        feed_source = feed_url

    xml_ids, public_ids = build_feed_index(feed_bytes)
    configured_entries = list(config.get("entries", []))
    entries = configured_entries
    if config.get("auto_discover_output_dirs"):
        discovered_entries = discover_entries(
            output_root=output_root,
            configured_entries=configured_entries,
            xml_ids=xml_ids,
            public_ids=public_ids,
        )
        entries = configured_entries + discovered_entries
        if discovered_entries:
            print(
                "discovered: "
                + ", ".join(str(entry["output_dir"]) for entry in discovered_entries)
            )
    entries = iter_entries(entries, selected)

    if not entries:
        print("No entries selected for sync.")
        return 0

    renderer_signature = render_signature()
    run_started_at = datetime.now(timezone.utc).isoformat()
    synced = 0
    skipped = 0
    failed = 0

    for entry in entries:
        ad_id = str(entry["ad_id"])
        output_dir = str(entry.get("output_dir") or ad_id)
        entry_state = state["entries"].get(output_dir, {})

        try:
            ad = parse_feed_ad(feed_bytes, ad_id)
            xml_id = text_of(ad, "Id")
            public_id = public_id_from_xml_id(xml_id)
            source_signature = ad_signature(ad, renderer_signature)
            target_dir = output_root / output_dir
            needs_refresh = force
            needs_refresh = needs_refresh or entry_state.get("source_signature") != source_signature
            needs_refresh = needs_refresh or not (target_dir / "presentation.html").exists()
            needs_refresh = needs_refresh or not (target_dir / "index.html").exists()
            needs_refresh = needs_refresh or not (target_dir / LOGO_PATH.name).exists()

            if needs_refresh:
                html_content = build_html(ad)
                ensure_output(output_root, output_dir, html_content)
                action = "updated"
                synced += 1
            else:
                action = "skipped"
                skipped += 1

            state["entries"][output_dir] = {
                "ad_id": ad_id,
                "xml_id": xml_id,
                "public_id": public_id,
                "title": text_of(ad, "Title"),
                "source_signature": source_signature,
                "last_checked_at": run_started_at,
                "last_updated_at": run_started_at if needs_refresh else entry_state.get("last_updated_at"),
            }
            print(f"{action}: {output_dir} ({xml_id or ad_id})")
        except Exception as exc:
            failed += 1
            print(f"failed: {output_dir} ({ad_id}) -> {exc}", file=sys.stderr)

    state["feed_source"] = feed_source
    state["renderer_signature"] = renderer_signature
    state["last_run_at"] = run_started_at
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"summary: updated={synced} skipped={skipped} failed={failed} output_root={output_root}"
    )
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Synchronizes managed Novactiv presentations with the latest XML feed."
    )
    parser.add_argument(
        "--config",
        default=str(BASE_DIR / "managed_presentations.json"),
        help="Path to JSON config with managed presentation entries.",
    )
    parser.add_argument(
        "--feed-url",
        default=FEED_URL,
        help="XML feed URL. Ignored when --feed-file is provided.",
    )
    parser.add_argument(
        "--feed-file",
        help="Local XML file for testing instead of downloading the feed.",
    )
    parser.add_argument(
        "--output-root",
        help="Override output root directory from config.",
    )
    parser.add_argument(
        "--state-file",
        help="Override state file path from config.",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        help="Optional list of ad_id or output_dir values to sync.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild selected presentations even if the feed content has not changed.",
    )
    args = parser.parse_args()

    return sync_presentations(
        config_path=Path(args.config).resolve(),
        feed_url=args.feed_url,
        feed_file=Path(args.feed_file).resolve() if args.feed_file else None,
        output_root_override=Path(args.output_root).resolve() if args.output_root else None,
        state_file_override=Path(args.state_file).resolve() if args.state_file else None,
        selected=set(args.only) if args.only else None,
        force=args.force,
    )


if __name__ == "__main__":
    raise SystemExit(main())
