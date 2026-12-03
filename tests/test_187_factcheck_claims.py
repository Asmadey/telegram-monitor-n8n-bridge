"""Проверка фактов, шаг 1: утверждения и пакет доказательств (задача 15.19).

Решения владельца 2026-12-03 (`docs/PLAN.md`, раздел 19, «Проверка фактов»):

- утверждения выделяет LLM активного провайдера (тот же выбор модели, что у
  автора): до N штук `{claim, query, kind, why}`; мнения, прогнозы и эмоции —
  не утверждения; OpenRouter получает json_schema, Ollama — разбор JSON из
  текста; лишнее сверх N режет КОД, а не только просьба в промпте;
- ссылки из поста извлекает КОД (текст + сущности Telegram), не модель:
  только http(s);
- Tavily: поиск по каждому утверждению ПАРАЛЛЕЛЬНО (HTTP, не сессия БД) и
  Extract ссылок поста (≤ 5); пакет — нумерованные источники [1]..[K] с
  привязкой к утверждениям;
- сбой, лимит, нет ключа — пакет «нет данных» с причиной, без исключения:
  комментарий пишется без проверки.

Граница — подставные LLM (caller) и Tavily (`httpx.MockTransport`). Посты —
два реальных поста владельца (фикстуры ниже).
"""

import asyncio
import importlib
import importlib.util
import json
from types import SimpleNamespace

import httpx
import pytest

pytestmark = pytest.mark.asyncio

ANTHROPIC = "https://www.anthropic.com/news/joint-statement-post-quantum-cryptography"
FILIPPO = "https://words.filippo.io/nsa-advisory/"
NSA = (
    "https://www.nsa.gov/Press-Room/Press-Releases-Statements/Press-Release-View/"
    "Article/4662453/joint-statement-from-oncd-nsa-and-cisa-on-recent-advances-"
    "in-cryptographic-and/"
)

POST_1 = (
    "Теперь уже вроде очевидно, что все это не шутки, но не очевидно что делать. "
    "Антропик, Эпл, Майкрософт, Гугл и Клаудфлейр выпустили совместный "
    "vague-анонс из одной строчки «страшно, паникуйте "
    f"({ANTHROPIC})» не объяснив ни одной детали. В отличии от воскресенья, это "
    "реальная угроза. … Я писал о том, что самая большая угроза была бы взлом "
    "RSA или ECDSA, а тут, кажется, есть риск обоих. … Но реальный вопрос в "
    "стоимости взлома одного ключа …"
)
POST_2 = (
    f"Судя по этому ({FILIPPO}) ревью анонса, речь может идти о уязвимости в "
    "схемах построенных на 256-битных эллиптических кривых, что является куда "
    "большей угрозой. Это ломает Биткоин, Эфир и почти любой другой блокчейн, "
    "SSH и TLS, а так же многие схемы zk. Угроза, видимо, реальная, но не "
    f"острая. … В соседнем заявлении ({NSA}) они называют угрозу не "
    "«сиюминутной и распространенной» …"
)
NO_FACTS = "Как же хочется отпуска. Всем хороших выходных!"

CLAIMS_POST_2 = [
    {
        "claim": "Уязвимость затрагивает схемы на 256-битных эллиптических кривых",
        "query": "NSA advisory 256-bit elliptic curve vulnerability",
        "kind": "news",
        "why": "техническое утверждение о свежем анонсе",
    },
    {
        "claim": "NSA, ONCD и CISA назвали угрозу не сиюминутной",
        "query": "joint statement ONCD NSA CISA cryptographic advances not imminent",
        "kind": "news",
        "why": "заявление ведомств",
    },
    {
        "claim": "Уязвимость ломает Биткоин и Эфир",
        "query": "elliptic curve vulnerability Bitcoin Ethereum secp256k1",
        "kind": "general",
        "why": "следствие для блокчейнов",
    },
    {
        "claim": "Уязвимость ломает SSH и TLS",
        "query": "elliptic curve vulnerability SSH TLS",
        "kind": "general",
        "why": "следствие для протоколов",
    },
    {
        "claim": "Уязвимость ломает схемы zk",
        "query": "elliptic curve vulnerability zero knowledge proofs",
        "kind": "general",
        "why": "следствие для zk",
    },
]


def _fc():
    spec = importlib.util.find_spec("app.services.factcheck")
    assert spec is not None, "нет модуля app/services/factcheck.py (15.19)"
    return importlib.import_module("app.services.factcheck")


class LLM:
    """Подставная модель: `caller(payload) -> (text, tokens)`."""

    def __init__(self, answer, tokens=40):
        self.answer = answer
        self.tokens = tokens
        self.calls: list[dict] = []

    async def __call__(self, payload):
        self.calls.append(payload)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer, self.tokens


def _claims_answer(claims) -> str:
    return json.dumps({"claims": claims}, ensure_ascii=False)


class Tavily:
    """Подставной Tavily: отвечает по пути, считает одновременные запросы."""

    def __init__(self, *, status=200, delay=0.05, search_hits=3):
        self.status = status
        self.delay = delay
        self.search_hits = search_hits
        self.requests: list[dict] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append({"path": request.url.path, "body": body})
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.in_flight -= 1
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": {"error": "limit"}})
        if request.url.path == "/search":
            slug = body["query"].split()[0].lower()
            hits = [
                {
                    "title": f"{body['query']} — {i}",
                    "url": f"https://example-{slug}.org/{i}",
                    "content": f"Фрагмент {i} про {body['query']}",
                    "score": 0.9 - i / 10,
                }
                for i in range(self.search_hits)
            ]
            return httpx.Response(200, json={"results": hits, "usage": {"credits": 1}})
        pages = [
            {"url": url, "raw_content": f"Текст страницы {url}"} for url in body["urls"]
        ]
        return httpx.Response(
            200, json={"results": pages, "failed_results": [], "usage": {"credits": 1}}
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def paths(self, path: str) -> list[dict]:
        return [r["body"] for r in self.requests if r["path"] == path]


async def _gather(text, llm, tavily, *, max_claims=3, api_key="tvly-test", **kw):
    fc = _fc()
    return await fc.gather_evidence(
        post=text,
        links=fc.post_links(text, kw.pop("entities", None)),
        api_key=api_key,
        caller=llm,
        provider=kw.pop("provider", "openrouter"),
        model="writer/model",
        max_claims=max_claims,
        transport=tavily.transport() if tavily else None,
    )


# --------------------------------------------------------------------------
# Ссылки поста — код, а не модель
# --------------------------------------------------------------------------


async def test_post_links_come_from_text_and_entities_only_http():
    fc = _fc()
    assert fc.post_links(POST_1) == [ANTHROPIC], fc.post_links(POST_1)
    assert fc.post_links(POST_2) == [FILIPPO, NSA], fc.post_links(POST_2)
    # ссылка-сущность (текст «ревью» со скрытым адресом) — тоже ссылка поста
    entities = [
        SimpleNamespace(url="https://hidden.example.org/review"),
        SimpleNamespace(url="javascript:alert(1)"),
        SimpleNamespace(offset=0, length=4),  # жирный — не ссылка
    ]
    found = fc.post_links("Текст без адресов", entities)
    assert found == ["https://hidden.example.org/review"], found


# --------------------------------------------------------------------------
# Утверждения
# --------------------------------------------------------------------------


async def test_claims_prompt_cuts_opinions_and_code_cuts_to_n():
    llm = LLM(_claims_answer(CLAIMS_POST_2))
    tavily = Tavily()
    evidence = await _gather(POST_2, llm, tavily, max_claims=3)

    system = llm.calls[0]["messages"][0]["content"].lower()
    for word in ("мнени", "прогноз", "эмоци"):
        assert word in system, f"промпт извлечения не отсекает «{word}»"
    assert "англ" in system, "промпт не просит запрос на английском"
    assert POST_2 in llm.calls[0]["messages"][1]["content"], "пост не ушёл модели"
    # OpenRouter — строгая схема
    fmt = llm.calls[0].get("response_format") or {}
    assert fmt.get("type") == "json_schema", fmt

    assert len(evidence.claims) == 3, "код не обрезал утверждения до N"
    assert evidence.claims[0].claim.startswith("Уязвимость затрагивает")
    assert "NSA" in evidence.claims[1].claim
    assert evidence.claims[0].kind == "news"
    assert evidence.tokens == 40


async def test_ollama_claims_are_parsed_from_free_text():
    raw = "Вот утверждения:\n```json\n" + _claims_answer(CLAIMS_POST_2[:2]) + "\n```"
    llm = LLM(raw)
    evidence = await _gather(POST_2, llm, Tavily(), provider="ollama")
    assert "response_format" not in llm.calls[0], "Ollama не умеет схему"
    assert [c.claim for c in evidence.claims] == [
        CLAIMS_POST_2[0]["claim"],
        CLAIMS_POST_2[1]["claim"],
    ]


async def test_garbage_claims_are_dropped_and_kind_normalized():
    fc = _fc()
    claims = fc.parse_claims(
        json.dumps(
            {
                "claims": [
                    {"claim": "", "query": "x"},
                    "строка вместо объекта",
                    {"claim": "Факт без запроса", "kind": "weird"},
                ]
            },
            ensure_ascii=False,
        ),
        max_claims=3,
    )
    assert len(claims) == 1
    assert claims[0].query == "Факт без запроса", (
        "без запроса ищем по самому утверждению"
    )
    assert claims[0].kind == "general"


async def test_post_without_facts_calls_no_search():
    llm = LLM(_claims_answer([]))
    tavily = Tavily()
    evidence = await _gather(NO_FACTS, llm, tavily)
    assert evidence.claims == []
    assert not tavily.requests, "поиск позван по посту без утверждений"
    assert evidence.reason is None


# --------------------------------------------------------------------------
# Tavily: параллельно, ≤ N, ссылки поста — в extract
# --------------------------------------------------------------------------


async def test_search_runs_in_parallel_per_claim_and_links_go_to_extract():
    llm = LLM(_claims_answer(CLAIMS_POST_2))
    tavily = Tavily(delay=0.05)
    evidence = await _gather(POST_2, llm, tavily, max_claims=3)

    searches = tavily.paths("/search")
    assert len(searches) == 3, f"поисков {len(searches)}, а утверждений 3"
    assert tavily.max_in_flight >= 3, "поиск шёл по очереди, а не параллельно"
    news = [s for s in searches if s.get("topic") == "news"]
    assert len(news) == 2, "свежие события ищутся с topic=news"
    extracts = tavily.paths("/extract")
    assert len(extracts) == 1, "ссылки поста не ушли в extract"
    assert extracts[0]["urls"] == [FILIPPO, NSA]
    assert evidence.credits == pytest.approx(4.0)


async def test_extract_takes_at_most_five_links():
    llm = LLM(_claims_answer(CLAIMS_POST_2[:1]))
    tavily = Tavily()
    text = "Факт. " + " ".join(f"https://site{i}.example.org/a" for i in range(8))
    await _gather(text, llm, tavily)
    assert len(tavily.paths("/extract")[0]["urls"]) == 5


async def test_evidence_numbers_sources_and_binds_them_to_claims():
    llm = LLM(_claims_answer(CLAIMS_POST_2))
    tavily = Tavily(search_hits=2)
    evidence = await _gather(POST_2, llm, tavily, max_claims=2)

    numbers = [s.n for s in evidence.sources]
    assert numbers == list(range(1, len(numbers) + 1)), numbers
    urls = [s.url for s in evidence.sources]
    assert len(urls) == len(set(urls)), "источник повторён"
    assert FILIPPO in urls and NSA in urls, "страницы из поста не в пакете"
    for source in evidence.sources:
        assert source.url.startswith("https://") and source.title is not None
        assert source.snippet, "у источника нет фрагмента"
    first = [s for s in evidence.sources if 0 in s.claims and s.origin == "search"]
    second = [s for s in evidence.sources if 1 in s.claims and s.origin == "search"]
    assert len(first) == 2 and len(second) == 2, "источники не привязаны к утверждениям"
    assert evidence.links_by_number() == {s.n: s.url for s in evidence.sources}

    again = _fc().Evidence.from_json(json.loads(json.dumps(evidence.to_json())))
    assert again is not None and again.to_json() == evidence.to_json()


# --------------------------------------------------------------------------
# Сбой — «нет данных», не исключение
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status,reason", [(432, "quota"), (429, "rate_limited")])
async def test_tavily_limit_gives_no_data_with_reason(status, reason):
    llm = LLM(_claims_answer(CLAIMS_POST_2))
    evidence = await _gather(POST_2, llm, Tavily(status=status))
    assert evidence.reason == reason
    assert evidence.sources == []
    assert evidence.reason_text, "причина без текста для журнала"
    assert evidence.to_json()["reason"] == reason


async def test_no_tavily_key_skips_everything():
    llm = LLM(_claims_answer(CLAIMS_POST_2))
    tavily = Tavily()
    evidence = await _gather(POST_2, llm, tavily, api_key="")
    assert evidence.reason == "no_key"
    assert not llm.calls, "без ключа Tavily утверждения выделять незачем"
    assert not tavily.requests


async def test_llm_failure_gives_no_data_not_exception():
    llm = LLM(RuntimeError("boom"))
    tavily = Tavily()
    evidence = await _gather(POST_2, llm, tavily)
    assert evidence.reason == "claims"
    assert "утвержден" in evidence.reason_text
    assert not tavily.requests


# --------------------------------------------------------------------------
# Слушатель кладёт ссылки поста в задачу
# --------------------------------------------------------------------------


async def test_listener_puts_post_links_with_entities_into_the_job(db, db_engine, user):
    from tests.test_175_commenter_listener import _event, _fire, _jobs, _msg, _setup

    env = await _setup(db, db_engine, user)
    message = _msg(42, minutes=1, text=POST_2)
    message.entities = [SimpleNamespace(url="https://hidden.example.org/review")]
    await _fire(env, user, _event(message))
    jobs = await _jobs(db)
    assert len(jobs) == 1, jobs
    payload = json.loads(jobs[0].payload_json)
    assert payload.get("links") == [
        FILIPPO,
        NSA,
        "https://hidden.example.org/review",
    ], payload.get("links")
