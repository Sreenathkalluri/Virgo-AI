"""Publish a property knowledge corpus from a local folder."""
import argparse
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from knowledge import publish_knowledge
from pms_config import properties


def documents_from(directory):
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        source = path.relative_to(directory).as_posix()
        if path.suffix.lower() in {".md", ".txt"}:
            yield source, path.read_text(encoding="utf-8-sig")
        elif path.suffix.lower() == ".pdf":
            from pypdf import PdfReader

            for number, page in enumerate(PdfReader(path).pages, start=1):
                text = page.extract_text()
                if text and text.strip():
                    yield f"{source} (page {number})", text


def booking_profiles(prop):
    from pms_cache import cache

    _, pages = cache().scan(prop, "reservations")
    profiles = []
    for page in pages:
        for row in page:
            try:
                start = date.fromisoformat(row["start"])
                end = date.fromisoformat(row["end"])
            except (KeyError, TypeError, ValueError):
                continue
            status = row.get("status")
            if status not in ("confirmed", "checked_in", "checked_out", "canceled", "no_show", "not_confirmed"):
                status = "unspecified"
            nights = (end - start).days
            if nights < 0:
                continue
            text = f"Stay from {start} to {end}. Length of stay {nights} nights. Status {status}."
            party_size = row.get("party_size")
            if type(party_size) is int and party_size >= 0:
                text += f" Party size {party_size}."
            profiles.append(text)
    for text in sorted(set(profiles)):
        yield "Reservation cache profile", text


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("property_id")
    parser.add_argument("directory", nargs="?", type=Path)
    parser.add_argument("--bookings", action="store_true", help="Index anonymized cached booking profiles.")
    args = parser.parse_args()
    prop = properties().get(args.property_id)
    if prop is None:
        parser.error("Select an enabled property from PMS_PROPERTIES.")
    if args.bookings and args.directory is not None:
        parser.error("Use --bookings without a document directory.")
    if not args.bookings and (args.directory is None or not args.directory.is_dir()):
        parser.error("Provide a directory containing the complete property corpus.")
    url = os.getenv("KNOWLEDGE_REDIS_URL")
    if not url:
        parser.error("Set KNOWLEDGE_REDIS_URL to a Redis server with Search and Query support.")
    if args.bookings:
        count = publish_knowledge(prop, booking_profiles(prop), url, corpus="bookings")
    else:
        count = publish_knowledge(prop, documents_from(args.directory), url)
    print(f"Published {count} searchable chunks for {prop.id}.")


if __name__ == "__main__":
    main()
