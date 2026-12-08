import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"

# Focused starting collection: childhood asthma mentioning Uganda
# in the title or abstract. This is not a comprehensive global search.
QUERY = (
    "TITLE_ABS:asthma AND TITLE_ABS:Uganda "
    "AND (TITLE_ABS:child* OR TITLE_ABS:adolescen* "
    "OR TITLE_ABS:pediatric OR TITLE_ABS:paediatric "
    "OR TITLE_ABS:school*) "
    "AND OPEN_ACCESS:y"
)

TEMPORARY_ERRORS = {429, 500, 502, 503, 504}


def log(message):
    print(message, flush=True)


def fetch(path, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "LANFORTE-Evidence-Importer/1.1"},
    )

    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                return response.read()

        except urllib.error.HTTPError as error:
            if error.code not in TEMPORARY_ERRORS or attempt == 2:
                raise
            log(
                f"  Source returned HTTP {error.code}; "
                f"retrying ({attempt + 1}/2)..."
            )

        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            log(f"  Connection interrupted; retrying ({attempt + 1}/2)...")

        time.sleep(3 * (attempt + 1))


def approved_license(root):
    # Only explicit CC BY or CC0 URLs pass automatically.
    # Other licences remain pending review.
    for licence in root.findall(
        "./front/article-meta/permissions/license"
    ):
        values = list(licence.itertext())

        for element in licence.iter():
            values.extend(element.attrib.values())

        for value in values:
            urls = re.findall(
                r"https?://(?:www\.)?creativecommons\.org/"
                r"(?:licenses/by|publicdomain/zero)/"
                r"(?:1\.0|2\.0|2\.5|3\.0|4\.0)"
                r"(?:/[^\s<>\"']*)?",
                value,
            )
            if urls:
                return urls[0]

    return None


def make_client():
    required = [
        "R2_ENDPOINT_URL",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
    ]

    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            "Missing GitHub secrets: " + ", ".join(missing)
        )

    return boto3.client(
        "s3",
        endpoint_url=os.environ["R2_ENDPOINT_URL"].strip(),
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
        aws_secret_access_key=os.environ[
            "R2_SECRET_ACCESS_KEY"
        ].strip(),
        region_name="auto",
    )


def already_stored(client, bucket, key):
    try:
        client.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as error:
        code = str(error.response["Error"]["Code"])

        if code in ("404", "NoSuchKey", "NotFound"):
            return False

        # Authentication and storage failures must remain visible.
        raise


def article_text(root):
    paragraphs = []

    for section_name in ("front", "body", "back"):
        section = root.find(section_name)
        if section is None:
            continue

        for element in section.iter():
            if element.tag in (
                "article-title", "title", "p", "ref", "license-p"
            ):
                text = " ".join(" ".join(element.itertext()).split())
                if text:
                    paragraphs.append(text)

    return "\n\n".join(paragraphs)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    if not 1 <= args.limit <= 100:
        raise ValueError("--limit must be between 1 and 100.")

    bucket = os.environ.get(
        "R2_BUCKET", "lanforte-asthma-evidence"
    )
    client = make_client() if args.upload else None

    log("Starting LANFORTE paper import.")
    log("Search: " + QUERY)
    log(f"Checking up to {args.limit} matching records.")
    log("Existing files will be preserved.")

    report = []
    seen = set()
    cursor = "*"

    while len(report) < args.limit:
        results = json.loads(fetch("search", {
            "query": QUERY,
            "format": "json",
            "pageSize": min(args.limit, 100),
            "cursorMark": cursor,
        }))

        log(f"Search reports {results.get('hitCount', 0)} matches.")

        papers = results.get("resultList", {}).get("result", [])
        if not papers:
            break

        for paper in papers:
            if len(report) >= args.limit:
                break

            identifier = paper.get("pmcid") or (
                str(paper.get("source")) + ":" + str(paper.get("id"))
            )
            if identifier in seen:
                continue
            seen.add(identifier)

            pmcid = paper.get("pmcid")
            title = paper.get("title", "Untitled")
            row = {
                "pmcid": pmcid,
                "title": title,
                "status": "pending",
            }
            report.append(row)

            log(f"\n[{len(report)}/{args.limit}] {title}")

            if not pmcid:
                row["status"] = "no_full_text_identifier"
                log("  Skipped: no PMC full-text identifier.")
                continue

            key = f"papers/{pmcid}.txt"

            if client and already_stored(client, bucket, key):
                row["status"] = "already_stored"
                log("  Already in R2; skipped.")
                continue

            try:
                xml_data = fetch(pmcid + "/fullTextXML")
                root = ET.fromstring(xml_data)
            except (
                urllib.error.HTTPError,
                urllib.error.URLError,
                TimeoutError,
                ET.ParseError,
            ) as error:
                row["status"] = "download_failed"
                row["error"] = str(error)
                log(f"  Download failed: {error}")
                log("  Continuing with the next paper.")
                continue

            licence = approved_license(root)
            if not licence:
                row["status"] = "licence_review_required"
                log("  Held for licence review; not uploaded.")
                continue

            body = root.find("body")
            if body is None or not "".join(body.itertext()).strip():
                row["status"] = "missing_article_body"
                log("  Skipped: full article body is missing.")
                continue

            paper.update({
                "licence": licence,
                "sourceUrl": (
                    f"https://europepmc.org/article/PMC/{pmcid}"
                ),
                "retrievedAt": datetime.now(timezone.utc).isoformat(),
                "editorialStatus": "not_reviewed",
                "searchQuery": QUERY,
            })

            content = (
                json.dumps(paper, ensure_ascii=False, indent=2)
                + "\n\n"
                + article_text(root)
            ).encode("utf-8")

            if client:
                # R2 errors stop the job rather than being hidden.
                client.put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=content,
                    ContentType="text/plain; charset=utf-8",
                    Metadata={"editorial-status": "not-reviewed"},
                )
                row["status"] = "uploaded"
                log(f"  Uploaded: {key}")
            else:
                row["status"] = "eligible_dry_run"
                log("  Eligible; dry run only.")

            time.sleep(0.5)

        next_cursor = results.get("nextCursorMark")
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor

    counts = {}
    for row in report:
        status = row["status"]
        counts[status] = counts.get(status, 0) + 1

    log("\n=== IMPORT SUMMARY ===")
    log(json.dumps(counts, indent=2))
    log("\n=== PAPER REPORT ===")
    log(json.dumps(report, ensure_ascii=False, indent=2))

    failures = counts.get("download_failed", 0)
    usable = sum(counts.get(status, 0) for status in (
        "uploaded", "already_stored", "eligible_dry_run"
    ))

    if failures:
        log(
            f"::warning::{failures} paper download(s) failed. "
            "Successful uploads remain stored."
        )
        if not usable:
            log("No usable papers were obtained in this run.")
            raise SystemExit(1)

    if not report:
        log("::warning::The search returned no candidate records.")

    log("Finished. Imported papers still require editorial review.")


if __name__ == "__main__":
    main()
