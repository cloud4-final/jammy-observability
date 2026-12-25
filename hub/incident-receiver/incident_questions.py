"""Answer operational questions from the currently stored incident evidence."""

from html import escape
import unicodedata


MAX_QUESTION = 180
TOPICS = {
    "checks": ("다음", "점검", "뭘 확인", "어디를 확인"),
    "unknowns": ("보류", "미확인", "모르", "불확실"),
    "evidence": ("원인", "왜", "근거", "ack", "적체", "장애"),
}


def answer(report, question):
    if not isinstance(question, str) or not 0 < len(question.strip()) <= MAX_QUESTION:
        raise ValueError("Ask one question of at most 180 characters")
    query = unicodedata.normalize("NFKC", question).casefold()
    if any(word in query for word in ("승인해", "승인 해", "실행해", "실행 해", "승격해", "전환해", "삭제해")):
        return {"text": "복구 승인은 운영자 콘솔의 기존 승인 절차에서 진행해 주세요.", "evidence": []}
    refs = []
    if any(word in query for word in TOPICS["checks"]):
        text = " ".join(report["next_checks"]) or "등록된 다음 확인 항목이 없습니다."
    elif any(word in query for word in TOPICS["unknowns"]):
        text = " ".join(report["unknowns"]) or "추가 미확인 항목이 기록되지 않았습니다."
    elif any(word in query for word in TOPICS["evidence"]):
        claims = report["claims"]
        refs = [ref["id"] for claim in claims for ref in claim["evidence"]]
        text = " ".join(claim["text"] for claim in claims) or "확인된 원인 근거가 부족해 판단을 보류합니다."
    else:
        text = "현재 사건의 원인 근거, 판단 보류 항목, 다음 확인 절차를 물어볼 수 있습니다."
    return {"text": text, "evidence": list(dict.fromkeys(refs))}


def question_panel(incident_id):
    action = f"/ops/incidents/{escape(incident_id, quote=True)}/question"
    return f"""
<section class="card" id="incident-questions">
  <h2>장애 근거 질문</h2>
  <div id="incident-question-history" aria-live="polite"></div>
  <form id="incident-question-form" method="post" action="{action}">
    <label for="incident-question">현재 사건에 질문하기</label>
    <input id="incident-question" name="question" maxlength="{MAX_QUESTION}" required
      autocomplete="off" placeholder="예: 다음에 무엇을 확인해야 하나요?">
    <button type="submit">질문</button>
  </form>
</section>
<script>
document.getElementById("incident-question-form").addEventListener("submit", async (event) => {{
  event.preventDefault();
  const form = event.currentTarget;
  const field = form.elements.question;
  const button = form.querySelector("button");
  const history = document.getElementById("incident-question-history");
  const question = field.value.trim();
  if (!question || button.disabled) return;
  const row = document.createElement("p");
  row.textContent = question;
  history.append(row);
  button.disabled = true;
  try {{
    const response = await fetch(form.action, {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{question}}),
      signal: AbortSignal.timeout(5000),
    }});
    if (!response.ok) throw new Error("Question unavailable");
    const reply = await response.json();
    const answer = document.createElement("p");
    answer.textContent = reply.text + (reply.evidence.length ? " · 근거 " + reply.evidence.join(", ") : "");
    history.append(answer);
    field.value = "";
  }} catch (error) {{
    const notice = document.createElement("p");
    notice.textContent = "응답을 읽지 못했습니다. 이 사건의 판정과 로그를 확인해 주세요.";
    history.append(notice);
  }} finally {{
    button.disabled = false;
  }}
}});
</script>
"""
