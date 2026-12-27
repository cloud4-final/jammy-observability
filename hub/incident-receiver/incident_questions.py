"""Answer operational questions from the currently stored incident evidence."""

from html import escape
import unicodedata


MAX_QUESTION = 180
TOPICS = {
    "assessment": ("복구 시험", "시험 결과", "실패 기준", "합격 여부", "복구 판정"),
    "checks": ("다음", "점검", "뭘 확인", "어디를 확인"),
    "unknowns": ("보류", "미확인", "모르", "불확실"),
    "evidence": ("원인", "왜", "근거", "ack", "적체", "장애"),
}


def question_topic(question):
    if not isinstance(question, str) or not 0 < len(question.strip()) <= MAX_QUESTION:
        raise ValueError("Ask one question of at most 180 characters")
    query = unicodedata.normalize("NFKC", question).casefold()
    if any(word in query for word in ("승인해", "승인 해", "실행해", "실행 해", "승격해", "전환해", "삭제해")):
        return "approval"
    return next((topic for topic, words in TOPICS.items() if any(word in query for word in words)), "other")


def answer(report, question):
    topic = question_topic(question)
    if topic == "approval":
        return {"text": "복구 승인은 운영자 콘솔의 기존 승인 절차에서 진행해 주세요.", "evidence": []}
    refs = []
    if topic == "assessment":
        unknowns = " ".join(report["unknowns"])
        checks = " ".join(report["next_checks"])
        if report.get("status") == "hold" or report.get("hold_reasons"):
            summary = "근거가 부족하거나 서로 달라 현재 판정을 보류했습니다."
        else:
            summary = "현재 사건의 근거는 확인했습니다. 전체 복구 시험의 합격 여부는 별도 결과로 확인해야 합니다."
        parts = [summary]
        if unknowns:
            parts.append(f"미확인 항목은 {unknowns}")
        if checks:
            parts.append(f"다음 점검은 {checks}")
        text = " ".join(parts)
    elif topic == "checks":
        text = " ".join(report["next_checks"]) or "등록된 다음 확인 항목이 없습니다."
    elif topic == "unknowns":
        text = " ".join(report["unknowns"]) or "추가 미확인 항목이 기록되지 않았습니다."
    elif topic == "evidence":
        claims = report["claims"]
        refs = [ref["id"] for claim in claims for ref in claim["evidence"]]
        text = " ".join(claim["text"] for claim in claims) or "확인된 원인 근거가 부족해 판단을 보류합니다."
    else:
        text = "현재 사건의 원인 근거, 복구 시험 판정, 다음 확인 절차를 물어볼 수 있습니다."
    return {"text": text, "evidence": list(dict.fromkeys(refs))}


def question_panel(incident_id, *, choices=None):
    action = f"/ops/incidents/{escape(incident_id, quote=True)}/question" if incident_id else ""
    picker = ""
    if choices is not None:
        options = "".join(
            f'<option value="{escape(key, quote=True)}">{escape(label)}</option>' for key, label in choices
        )
        options = options or '<option value="">표시할 사건 없음</option>'
        picker = (
            '<label for="chat-incident">조사할 사건</label>'
            f'<select id="chat-incident" data-chat-select>{options}</select>'
        )
    return f"""
<section class="card incident-chat" id="incident-questions" aria-labelledby="incident-chat-title">
  <h2 id="incident-chat-title">장애 근거 채팅</h2>
  <p>이 사건에 기록된 판정과 관측 근거로 답변합니다.</p>
  {picker}
  <div id="incident-question-history" class="chat-history" role="log" aria-label="사건 대화">
    <article class="chat-message assistant">
      <strong>복구 도우미</strong><p>원인 근거, 판단을 보류한 항목, 다음 점검을 물어볼 수 있어요.</p>
    </article>
  </div>
  <form id="incident-question-form" class="chat-form" method="post" action="{action}">
    <div class="chat-suggestions" hidden>
      <button type="button" data-question>장애 원인 근거는?</button>
      <button type="button" data-question>아직 미확인인 항목은?</button>
      <button type="button" data-question>복구 시험은 어디까지 확인됐어?</button>
      <button type="button" data-question>다음 점검은?</button>
    </div>
    <label for="incident-question">질문 입력</label>
    <div class="chat-input">
      <input id="incident-question" name="question" maxlength="{MAX_QUESTION}" required
        autocomplete="off" placeholder="현재 사건에 대해 물어보세요">
      <button type="submit">보내기</button>
    </div>
  </form>
</section>
<script>
(() => {{
  const form = document.getElementById("incident-question-form");
  const field = form.elements.question;
  const send = form.querySelector('button[type="submit"]');
  const history = document.getElementById("incident-question-history");
  const suggestions = form.querySelector(".chat-suggestions");
  const picker = document.getElementById("chat-incident");
  const greeting = history.firstElementChild;
  const transcripts = new Map();
  let selectedIncident = picker?.value || "";
  suggestions.hidden = false;
  function selectIncident() {{
    if (!picker) return;
    const id = picker.value;
    if (id !== selectedIncident) {{
      transcripts.set(selectedIncident, [...history.children].slice(1));
      history.replaceChildren(greeting, ...(transcripts.get(id) || []));
      field.value = "";
      selectedIncident = id;
    }}
    if (id) form.action = "/ops/incidents/" + encodeURIComponent(id) + "/question";
    send.disabled = field.disabled = !id;
    suggestions.hidden = !id;
  }}
  if (picker) {{
    picker.addEventListener("change", selectIncident);
    document.addEventListener("click", event => {{
      const link = event.target.closest("[data-chat-incident]");
      if (!link || picker.disabled || event.button || event.ctrlKey || event.metaKey
          || event.altKey || event.shiftKey) return;
      const id = link.dataset.chatIncident;
      if (![...picker.options].some(option => option.value === id)) return;
      event.preventDefault();
      picker.value = id;
      selectIncident();
      document.getElementById("incident-questions").scrollIntoView({{block: "nearest"}});
      field.focus({{preventScroll: true}});
    }});
    selectIncident();
  }}
  for (const quick of suggestions.querySelectorAll("[data-question]")) {{
    quick.addEventListener("click", () => {{
      if (send.disabled) return;
      field.value = quick.textContent;
      form.requestSubmit();
    }});
  }}
  function addMessage(role, label, text) {{
    const message = document.createElement("article");
    message.className = "chat-message " + role;
    const name = document.createElement("strong");
    name.textContent = label;
    const body = document.createElement("p");
    body.textContent = text;
    message.append(name, body);
    history.append(message);
    return body;
  }}
  form.addEventListener("submit", async (event) => {{
    event.preventDefault();
    const question = field.value.trim();
    if (!question || send.disabled) return;
    addMessage("operator", "나", question);
    const body = addMessage("assistant", "복구 도우미", "사건 근거 확인 중…");
    field.value = "";
    send.disabled = true;
    if (picker) picker.disabled = true;
    send.textContent = "확인 중…";
    try {{
      const response = await fetch(form.action, {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify({{question}}),
        signal: AbortSignal.timeout(5000),
      }});
      if (!response.ok) throw new Error("Question unavailable");
      const reply = await response.json();
      body.textContent = reply.text;
      if (reply.evidence.length) {{
        const link = document.createElement("a");
        link.href = picker ? form.action.replace(/\/question$/, "/explain#assessment") : "#assessment";
        link.textContent = "판정 근거 " + reply.evidence.join(", ");
        body.after(link);
      }}
    }} catch {{
      body.textContent = "응답을 읽지 못했습니다. 질문을 다시 보내 주세요.";
      if (!field.value) field.value = question;
    }} finally {{
      send.disabled = false;
      if (picker) picker.disabled = false;
      send.textContent = "보내기";
    }}
  }});
}})();
</script>
"""


CHAT_STYLES = """
.incident-chat{margin-block:14px;overflow-wrap:anywhere}
.incident-chat>label{display:block;font-size:.84rem;font-weight:650;margin-top:12px}
.incident-chat select{width:100%;padding:8px;border-radius:8px;border:1px solid var(--line);color:inherit;background:var(--card);font:inherit}
.chat-history{display:grid;gap:12px;margin-top:16px}
.chat-message{max-width:min(90%,48rem);justify-self:start;border:1px solid var(--line);border-radius:14px 14px 14px 3px;padding:9px 14px;background:#f3f6fa}
.chat-message.operator{justify-self:end;background:var(--blue-bg);border-color:#d2e0fa;border-radius:14px 14px 3px 14px}
.chat-message strong{display:block;color:var(--sub);font-size:.78rem;margin-bottom:3px}
.chat-message p{white-space:pre-wrap}
.chat-message a{display:inline-block;font-size:.8rem;margin-top:4px}
.chat-form{margin-top:14px}
.chat-suggestions{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
.chat-suggestions[hidden]{display:none}
.chat-form label{display:block;font-size:.84rem;font-weight:650;margin-bottom:4px}
.chat-input{display:flex;flex-wrap:wrap;gap:8px}
.chat-input input{flex:1 1 12rem;min-width:0;border:1px solid #a7bce1;border-radius:8px;padding:10px;font:inherit;color:inherit}
.chat-form button{font:inherit;font-weight:650;cursor:pointer;padding:8px 12px;border:1px solid #cbd8ec;border-radius:8px;background:#fff;color:var(--blue)}
.chat-input button{color:#fff;background:var(--blue);border-color:var(--blue)}
.chat-form button:disabled{cursor:wait;opacity:.75}
@media(max-width:430px){.chat-message{max-width:96%}.chat-input button{flex:1}}
"""
