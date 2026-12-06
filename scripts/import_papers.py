import argparse
import json
import os
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
QUERY = "asthma AND Uganda AND (child* OR adolescen*) AND OPEN_ACCESS:y"


def fetch(path, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)

    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def approved_license(root):
    # Initially accept explicit CC BY and CC0 licences only.
    # Other licences require separate review.
    for node in root.findall("./front/article-meta/permissions/license"):
        for element in node.iter():
            for value in element.attrib.values():
                parsed = urllib.parse.urlparse(value)
                if parsed.hostname not in (
                    "creativecommons.org",
                    "www.creativecommons.org",
                ):
                    continue

                parts = parsed.path.strip("/").split("/")
                if len(parts) < 3:
                    continue

                allowed = parts[:2] in (
                    ["licenses", "by"],
                    ["publicdomain", "zero"],
                )
                if allowed and parts[2] in (
                    "1.0", "2.0", "2.5", "3.0", "4.0"
                ):
                    return value

    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    bucket = os.environ.get("R2_BUCKET", "lanforte-asthma-evidence")
    client = None

    if args.upload:
        import boto3
        from botocore.exceptions import ClientError

        client = boto3.client(
            "s3",
            endpoint_url=os.environ["R2_ENDPOINT_URL"],
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto",
        )

    report = []
    seen = set()
    cursor = "*"

    while len(report) < args.limit:
        results = json.loads(fetch("search", {
            "query": QUERY,
            "format": "json",
            "pageSize": 100,
            "cursorMark": cursor,
        }))

        papers = results.get("resultList", {}).get("result", [])
        if not papers:
            break

        for paper in papers:
            if len(report) >= args.limit:
                break

            pmcid = paper.get("pmcid")
            if not pmcid or pmcid in seen:
                continue
            seen.add(pmcid)

            key = "papers/" + pmcid + ".txt"

            if client:
                try:
                    client.head_object(Bucket=bucket, Key=key)
                    continue
                except ClientError as error:
                    code = str(error.response["Error"]["Code"])
                    if code not in ("404", "NoSuchKey", "NotFound"):
                        raise

            row = {
                "pmcid": pmcid,
                "title": paper.get("title"),
                "status": "pending",
            }
            report.append(row)

            try:
                root = ET.fromstring(fetch(pmcid + "/fullTextXML"))
                licence = approved_license(root)

                if not licence:
                    row["status"] = "licence_review_required"
                    continue

                paper.update({
                    "licence": licence,
                    "sourceUrl": (
                        "https://europepmc.org/article/PMC/" + pmcid
                    ),
                    "retrievedAt": datetime.now(timezone.utc).isoformat(),
                    "editorialStatus": "not_reviewed",
                    "searchQuery": QUERY,
                })

                sections = []
                for tag in ("front", "body", "back"):
                    element = root.find(tag)
                    if element is not None:
                        sections.append(" ".join(element.itertext()))

                content = (
                    json.dumps(paper, ensure_ascii=False, indent=2)
                    + "\n\n"
                    + "\n\n".join(sections)
                ).encode("utf-8")

                if client:
                    client.put_object(
                        Bucket=bucket,
                        Key=key,
                        Body=content,
                        ContentType="text/plain; charset=utf-8",
                    )
                    row["status"] = "uploaded"
                else:
                    row["status"] = "eligible_dry_run"

            except Exception as error:
                row["status"] = "error"
                row["error"] = str(error)
            finally:
                time.sleep(0.4)

        next_cursor = results.get("nextCursorMark")
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor

    print(json.dumps(report, indent=2))

    if any(row["status"] == "error" for row in report):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
