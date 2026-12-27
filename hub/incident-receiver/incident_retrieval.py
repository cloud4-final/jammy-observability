"""Retrieve current-incident evidence and let a local model select the cited facts."""

import http.client
import json
import re
from threading import BoundedSemaphore

from incident_questions import answer, question_topic


LIMIT = 6
TERM = re.compile(r"[\w-]{2,}")


def retrieve(report, question):
    terms = set(TERM.findall(question.casefold()))
    ranked = []
    for claim in report["claims"]:
        text, references = claim["text"], claim["evidence"]
        if not references or not 0 < len(text) <= 720:
            continue
        hit_count = sum(term in text.casefold() for term in terms)
        ranked.append((hit_count, text, references))
    ranked.sort(key=lambda item: item[0], reverse=True)
    matches = [item for item in ranked if item[0] > 0]
    return {str(i): (text, refs) for i, (_, text, refs) in enumerate((matches or ranked)[:LIMIT], 1)}


class LocalEvidenceModel:
    def __init__(self, port, model):
        if not 1 <= port <= 65535 or not model:
            raise ValueError("Configure a loopback model port and name")
        self.port = port
        self.model = model

    def __call__(self, question, candidates):
        schema = {
            "type": "object", "additionalProperties": False, "required": ["fact_id"],
            "properties": {"fact_id": {"type": "string", "enum": [*candidates, "none"]}},
        }
        messages = [
            {"role": "system", "content": "Choose one verified fact that directly answers the question. "
             "Return its fact_id, or none if no fact applies."},
            {"role": "user", "content": json.dumps({"question": question, "facts": candidates}, ensure_ascii=False)},
        ]
        payload = {"model": self.model, "messages": messages, "temperature": 0, "max_tokens": 32,
                   "chat_template_kwargs": {"enable_thinking": False},
                   "response_format": {"type": "json_schema", "json_schema": {
                       "name": "incident_evidence", "strict": True, "schema": schema}}}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            connection.request("POST", "/v1/chat/completions", json.dumps(payload, ensure_ascii=False).encode(),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("The local model did not answer")
            body = response.read(16385)
            if len(body) > 16384:
                raise ValueError("The local model response exceeded its limit")
            result = json.loads(body)
            selected = json.loads(result["choices"][0]["message"]["content"])
            if not isinstance(selected, dict) or set(selected) != {"fact_id"}:
                raise ValueError("The local model returned an invalid evidence reference")
            if not isinstance(selected["fact_id"], str) or selected["fact_id"] not in schema["properties"]["fact_id"]["enum"]:
                raise ValueError("The local model returned an unknown evidence reference")
            return {"ids": [selected["fact_id"]]}
        finally:
            connection.close()


class GroundedQuestions:
    def __init__(self, select, standby=None):
        self.select = select
        self.standby = standby
        self.slots = BoundedSemaphore(2)

    def __call__(self, report, question):
        if question_topic(question) != "evidence" or report.get("status") == "hold" or report.get("hold_reasons"):
            return answer(report, question)
        items = retrieve(report, question)
        if not items or not self.slots.acquire(blocking=False):
            return answer(report, question)
        try:
            candidates = {key: fact for key, (fact, _) in items.items()}
            try:
                selection = self.select(question, candidates)
            except (http.client.HTTPException, OSError, ValueError, TypeError, KeyError, IndexError):
                if self.standby is None:
                    raise
                selection = self.standby(question, candidates)
            if not isinstance(selection, dict) or set(selection) != {"ids"}:
                return answer(report, question)
            ids = selection["ids"]
            if ids == ["none"]:
                return {"text": "이 질문에 답할 확인된 근거가 부족해 판단을 보류합니다.", "evidence": []}
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 3
                    or any(not isinstance(key, str) or key not in items for key in ids)
                    or len(set(ids)) != len(ids)):
                return answer(report, question)
            facts = [items[key] for key in ids]
            return {"text": " ".join(text for text, _ in facts),
                    "evidence": list(dict.fromkeys(ref["id"] for _, refs in facts for ref in refs))}
        except (http.client.HTTPException, OSError, ValueError, TypeError, KeyError, IndexError):
            return answer(report, question)
        finally:
            self.slots.release()
