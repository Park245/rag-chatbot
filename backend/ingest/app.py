"""Data preparation Lambda.

S3 upload (docs/*.md) -> extract text and split by sub-heading (##) -> Bedrock Titan
Text Embeddings V2 -> S3 Vectors (vector + chunk text + source + category metadata).
Uploading the same document again deletes its old vectors first. Deleting the
document from S3 deletes its vectors.
"""
import json
import os
import re
import urllib.parse

import boto3

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime")
s3v = boto3.client("s3vectors")

VECTOR_BUCKET = os.environ["VECTOR_BUCKET"]
INDEX_NAME = os.environ["INDEX_NAME"]
EMBED_MODEL = "amazon.titan-embed-text-v2:0"
MAX_CHUNK = 900  # characters


def parse_markdown(raw):
    """Split front matter (key: value lines between ---) from the body."""
    meta, body = {}, raw
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    if m:
        for line in m.group(1).split("\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        body = m.group(2)
    return meta, body


def split_by_heading(body):
    """Return [(section_title, text)], one item per '## ' sub-heading."""
    sections, title, buf = [], "", []
    for line in body.split("\n"):
        if line.startswith("## "):
            if "".join(buf).strip():
                sections.append((title, "\n".join(buf).strip()))
            title, buf = line[3:].strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        sections.append((title, "\n".join(buf).strip()))
    return sections


def make_chunks(body):
    """Sub-heading sections; long sections are cut at line boundaries (~MAX_CHUNK chars)."""
    chunks = []
    for title, text in split_by_heading(body):
        piece = ""
        for line in text.split("\n"):
            if piece and len(piece) + len(line) > MAX_CHUNK:
                chunks.append((title, piece.strip()))
                piece = ""
            piece += line + "\n"
        if piece.strip():
            chunks.append((title, piece.strip()))
    return chunks


def embed(text):
    res = bedrock.invoke_model(
        modelId=EMBED_MODEL,
        body=json.dumps({"inputText": text[:8000], "dimensions": 1024, "normalize": True}),
    )
    return json.loads(res["body"].read())["embedding"]


def delete_doc_vectors(doc_id):
    """Delete every vector whose key starts with '<doc_id>#'."""
    keys, token = [], None
    while True:
        kw = {"vectorBucketName": VECTOR_BUCKET, "indexName": INDEX_NAME, "maxResults": 500}
        if token:
            kw["nextToken"] = token
        res = s3v.list_vectors(**kw)
        keys += [v["key"] for v in res.get("vectors", []) if v["key"].startswith(doc_id + "#")]
        token = res.get("nextToken")
        if not token:
            break
    for i in range(0, len(keys), 100):
        s3v.delete_vectors(vectorBucketName=VECTOR_BUCKET, indexName=INDEX_NAME, keys=keys[i:i + 100])
    return len(keys)


def ingest(bucket, key):
    raw = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
    meta, body = parse_markdown(raw)
    doc_id = meta.get("doc_id") or os.path.splitext(os.path.basename(key))[0]
    removed = delete_doc_vectors(doc_id)
    vectors = []
    for i, (section, text) in enumerate(make_chunks(body)):
        vectors.append({
            "key": f"{doc_id}#{i:03d}",
            "data": {"float32": embed(f"{meta.get('title', '')}\n{section}\n{text}")},
            "metadata": {
                "doc_id": doc_id,
                "category": meta.get("category", ""),
                "title": meta.get("title", ""),
                "publisher": meta.get("publisher", ""),
                "year": meta.get("year", ""),
                "url": meta.get("url", ""),
                "doc_type": meta.get("doc_type", ""),
                "basis": meta.get("basis", ""),
                "section": section,
                "text": text,
            },
        })
    for i in range(0, len(vectors), 50):
        s3v.put_vectors(vectorBucketName=VECTOR_BUCKET, indexName=INDEX_NAME, vectors=vectors[i:i + 50])
    print(json.dumps({"doc_id": doc_id, "removed": removed, "stored": len(vectors)}, ensure_ascii=False))
    return len(vectors)


def handler(event, context):
    for rec in event.get("Records", []):
        bucket = rec["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        if not key.endswith(".md"):
            continue
        if rec["eventName"].startswith("ObjectRemoved"):
            doc_id = os.path.splitext(os.path.basename(key))[0]
            print(json.dumps({"doc_id": doc_id, "removed": delete_doc_vectors(doc_id)}))
        else:
            ingest(bucket, key)
    return {"ok": True}
