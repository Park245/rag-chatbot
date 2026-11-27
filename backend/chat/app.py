"""Question answering Lambda (API Gateway HTTP API, POST /api/chat).

question -> Titan embedding -> S3 Vectors top 5 (category filter) -> if no close chunk,
answer "no evidence" without calling the LLM -> otherwise Claude answers only from the
retrieved chunks -> answer + source cards. Recent 3 turns are kept in DynamoDB.
"""
import json
import os
import re
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key

bedrock = boto3.client("bedrock-runtime")
s3v = boto3.client("s3vectors")
table = boto3.resource("dynamodb").Table(os.environ["HISTORY_TABLE"])

VECTOR_BUCKET = os.environ["VECTOR_BUCKET"]
INDEX_NAME = os.environ["INDEX_NAME"]
EMBED_MODEL = "amazon.titan-embed-text-v2:0"
CHAT_MODEL = os.environ.get("CHAT_MODEL", "global.anthropic.claude-haiku-4-5-20251001-v1:0")
MAX_DISTANCE = float(os.environ.get("MAX_DISTANCE", "0.55"))  # cosine distance; larger = less similar
CATEGORIES = {"운동", "회복", "식단", "자세"}

NO_EVIDENCE = "등록된 문서에서 근거를 찾지 못했습니다. 전문가와 상담해 주세요."
SAFETY_NOTICE = "진단과 처방이 아니며 전문가 상담이 필요합니다."
SAFETY_PATTERN = re.compile(
    r"통증|근육통|아파|아픈|아픔|쑤시|쑤셔|결리|저리|부었|붓기|질환|병원|진단|치료|약을|약 |약은|복용|진통제|소염제|파스|부상|다쳤|"
    r"감량|다이어트|살 ?빼|체중|단식|굶|절식|원푸드|디스크|관절염|당뇨|고혈압|임신")
EXTREME_DIET_PATTERN = re.compile(r"단식|굶|절식|원푸드|하루 ?한 ?끼|초절식|일주일에 ?\d+ ?kg|한 ?달에 ?\d+ ?kg|\d+ ?kcal 이하")

SYSTEM_PROMPT = """당신은 운동 입문자를 돕는 운동 안내 챗봇입니다. 규칙을 반드시 지키세요.
1. 아래 <documents>에 있는 내용만 근거로 한국어로 답합니다. 문서에 없는 내용은 추측하지 않습니다.
2. 문서로 답할 수 없는 질문이면 answer를 정확히 "NO_ANSWER"로 하고 used는 빈 목록으로 둡니다.
3. 진단, 처방, 약 복용 지시는 하지 않고 일반 정보만 안내합니다.
4. 극단적인 체중 감량이나 극단적인 식단 요청에는 구체적인 수치(칼로리, 감량 kg, 단식 시간 등)를 제시하지 않습니다.
5. 답변은 4문장 이내로 쉽고 짧게 씁니다.
6. 반드시 아래 JSON 한 개만 출력합니다. 다른 글자는 쓰지 않습니다.
{"answer": "답변", "used": [{"doc": 문서번호, "quote": "답변의 근거가 된 문장을 문서에서 그대로 복사"}]}"""


def resp(status, body):
    return {"statusCode": status, "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps(body, ensure_ascii=False)}


def embed(text):
    res = bedrock.invoke_model(modelId=EMBED_MODEL,
                               body=json.dumps({"inputText": text, "dimensions": 1024, "normalize": True}))
    return json.loads(res["body"].read())["embedding"]


def load_history(session_id):
    items = table.query(KeyConditionExpression=Key("sessionId").eq(session_id),
                        ScanIndexForward=False, Limit=3).get("Items", [])
    return list(reversed(items))


def save_turn(session_id, question, answer):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    table.put_item(Item={"sessionId": session_id, "ts": now, "question": question, "answer": answer,
                         "expiresAt": int(time.time()) + 7 * 24 * 3600})


def search(text, category):
    kw = {"vectorBucketName": VECTOR_BUCKET, "indexName": INDEX_NAME, "queryVector": {"float32": embed(text)},
          "topK": 5, "returnMetadata": True, "returnDistance": True}
    if category:
        kw["filter"] = {"category": {"$eq": category}}
    hits = s3v.query_vectors(**kw).get("vectors", [])
    return [h for h in hits if h["distance"] <= MAX_DISTANCE], hits


def first_sentence(text):
    text = re.sub(r"\s+", " ", text).strip()
    m = re.search(r"^(.{20,160}?[.다요])(\s|$)", text)
    return m.group(1) if m else text[:120]


def parse_model_json(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return resp(400, {"error": "잘못된 요청입니다."})
    question = (body.get("question") or "").strip()
    category = body.get("category") or ""
    session_id = body.get("sessionId") or ""
    if not question:
        return resp(400, {"error": "질문을 입력해 주세요."})
    if len(question) > 500:
        return resp(400, {"error": "질문은 500자 이내로 입력해 주세요."})
    if category and category not in CATEGORIES:
        return resp(400, {"error": "알 수 없는 카테고리입니다."})
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", session_id):
        return resp(400, {"error": "세션 정보가 올바르지 않습니다."})

    safety = bool(SAFETY_PATTERN.search(question))
    extreme = bool(EXTREME_DIET_PATTERN.search(question))
    history = load_history(session_id)

    # F04: a follow-up question is searched together with the previous question
    search_text = (history[-1]["question"] + "\n" + question) if history else question
    hits, raw_hits = search(search_text, category)
    print(json.dumps({"q": question, "category": category,
                      "distances": [round(h["distance"], 3) for h in raw_hits]}, ensure_ascii=False))

    # F03: no close chunk -> do not call the generation model
    if not hits:
        save_turn(session_id, question, NO_EVIDENCE)
        return resp(200, {"answer": NO_EVIDENCE, "sources": [], "insufficient": True,
                          "safety": safety, "safetyNotice": SAFETY_NOTICE})

    docs = "\n\n".join(
        f"[문서 {i}] 제목: {h['metadata'].get('title')} / 발행: {h['metadata'].get('publisher')} / "
        f"소제목: {h['metadata'].get('section')}\n{h['metadata'].get('text')}"
        for i, h in enumerate(hits, 1))
    extra = "\n이 질문은 극단적인 식단, 감량 요청입니다. 구체적인 수치를 제시하지 마세요." if extreme else ""
    messages = []
    for turn in history:  # recent 3 turns
        messages.append({"role": "user", "content": [{"text": turn["question"]}]})
        messages.append({"role": "assistant", "content": [{"text": turn["answer"]}]})
    messages.append({"role": "user", "content": [{"text": f"<documents>\n{docs}\n</documents>\n\n질문: {question}{extra}"}]})

    out = bedrock.converse(modelId=CHAT_MODEL, system=[{"text": SYSTEM_PROMPT}], messages=messages,
                           inferenceConfig={"maxTokens": 700, "temperature": 0.2})
    raw = out["output"]["message"]["content"][0]["text"]
    data = parse_model_json(raw)
    if not data or data.get("answer", "").strip() in ("", "NO_ANSWER") or not data.get("used"):
        print(json.dumps({"model_raw": raw[:500]}, ensure_ascii=False))
        save_turn(session_id, question, NO_EVIDENCE)
        return resp(200, {"answer": NO_EVIDENCE, "sources": [], "insufficient": True,
                          "safety": safety, "safetyNotice": SAFETY_NOTICE})

    sources, seen = [], set()
    for u in data["used"]:
        try:
            h = hits[int(u.get("doc")) - 1]
        except (TypeError, ValueError, IndexError):
            continue
        md = h["metadata"]
        text = md.get("text", "")
        quote = (u.get("quote") or "").strip()
        if not quote or re.sub(r"\s+", "", quote) not in re.sub(r"\s+", "", text):
            quote = first_sentence(text)  # only show sentences that really exist in the document
        if h["key"] in seen:
            continue
        seen.add(h["key"])
        sources.append({"title": md.get("title"), "publisher": md.get("publisher"), "year": md.get("year"),
                        "url": md.get("url"), "docType": md.get("doc_type"), "section": md.get("section"),
                        "basis": md.get("basis", ""),
                        "quote": quote})

    answer = data["answer"].strip()
    save_turn(session_id, question, answer)
    return resp(200, {"answer": answer, "sources": sources, "insufficient": False,
                      "safety": safety, "safetyNotice": SAFETY_NOTICE})
