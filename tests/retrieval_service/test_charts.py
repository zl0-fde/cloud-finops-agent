"""Charts in a PDF: 10 synthetic charts, read by a stand-in for the vision model,
checked against the page text. At least two disagree with their page on purpose
and must stay out of the index until a person approves them."""

import hashlib
import io
import json
from datetime import date

import pytest
from PIL import Image, ImageDraw

from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.retrieval import SearchRequest
from finops_agent.persistence.store import Store
from finops_agent.retrieval_service.bootstrap import build_knowledge_base
from finops_agent.retrieval_service.charts import (
    ChartImage,
    ClaudeChartReader,
    apply_reviews,
    extract_charts,
    process_charts,
    verify,
    with_charts,
)
from finops_agent.retrieval_service.documents import Block, make_document

fpdf = pytest.importorskip("fpdf")

# (title, unit, values as drawn on the chart, what the page text says)
CHARTS = [
    ("Tagging compliance by institution", "%", {"RGH": 96, "NCH": 91, "EBH": 88}, None),
    ("Commitment coverage by provider", "%", {"AWS": 72, "Azure": 64}, None),
    ("Idle volumes found per quarter", "count", {"Q1": 14, "Q2": 9, "Q3": 6}, None),
    ("Approval lead time by change class", "days", {"standard": 2, "major": 5}, None),
    ("Rightsizing acceptance rate", "%", {"accepted": 61, "declined": 39}, None),
    ("Budget alerts by threshold", "count", {"80%": 22, "100%": 7}, None),
    ("Snapshot retention by environment", "days", {"dev": 30, "prod": 90}, None),
    # The page says something else than the chart: must be stopped.
    ("Savings plan utilisation target", "%", {"target": 95, "floor": 85},
     "The target is 90 percent and the floor is 80 percent."),
    ("Unattributed cost share by cloud", "%", {"AWS": 4.5, "Azure": 7.5},
     "AWS 4.5 percent and Azure 6.5 percent of spend had no owner tag."),
    # The page states no numbers at all: nothing to check against.
    ("Change freeze weeks per year", "count", {"clinical": 6, "research": 2},
     "Freeze weeks are agreed with each institution every year."),
]  # fmt: skip


def draw(title: str, values: dict[str, float]) -> Image.Image:
    image = Image.new("RGB", (480, 300), "white")
    pen = ImageDraw.Draw(image)
    pen.text((10, 10), title, fill="black")
    width = 400 // len(values)
    top = max(values.values())
    for index, (label, value) in enumerate(values.items()):
        height = int(220 * value / top)
        left = 40 + index * width
        pen.rectangle([left, 280 - height, left + width - 20, 280], fill=(37, 99, 235))
        pen.text((left, 284 - height - 16), f"{value:g}", fill="black")
        pen.text((left, 286), label, fill="black")
    return image


def pixels(data: bytes) -> str:
    return hashlib.sha256(Image.open(io.BytesIO(data)).convert("RGB").tobytes()).hexdigest()


def build_pdf() -> tuple[bytes, dict[str, str]]:
    """A 10-page synthetic guideline, one chart per page, and what a correct reader says."""
    pdf = fpdf.FPDF()
    replies: dict[str, str] = {}
    for title, unit, values, page_text in CHARTS:
        pdf.add_page()
        pdf.set_font("helvetica", size=11)
        text = page_text or (
            f"{title}: "
            + ", ".join(
                f"{label} {value:g}{' percent' if unit == '%' else ''}"
                for label, value in values.items()
            )  # fmt: skip
            + "."
        )
        pdf.multi_cell(0, 6, text)
        image = draw(title, values)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        pdf.image(buffer, x=15, y=40, w=160)
        replies[pixels(buffer.getvalue())] = json.dumps(
            {
                "title": title,
                "category": "by group",
                "unit": unit,
                "values": [{"label": k, "value": v} for k, v in values.items()],
                "takeaway": f"{title} differs by group.",
            }
        )
    return bytes(pdf.output()), replies


class StandInReader:
    """Answers as a correct vision model would: what is drawn on the chart."""

    model_id = "stand-in-vision"

    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = replies
        self.media_types: list[str] = []

    def read(self, image: bytes, media_type: str) -> str:
        self.media_types.append(media_type)
        return self.replies[pixels(image)]


@pytest.fixture(scope="module")
def pdf():
    return build_pdf()


def guideline(charts_blocks=()):
    return make_document(
        document_id="POL-OPS-099",
        version="1.0",
        title="Synthetic Chart Guideline",
        doc_type="internal_policy",
        effective_from=date(2026, 1, 1),
        source_uri="hypothetical/meridian/POL-OPS-099_v1.0.pdf",
        blocks=(
            Block("heading", "Synthetic Chart Guideline", level=1),
            Block("heading", "1. Purpose", level=2),
            Block("paragraph", "This guideline explains the figures in its charts."),
            *charts_blocks,
        ),
    )


def test_ten_charts_are_extracted_and_the_three_that_disagree_are_held_back(pdf):
    content, replies = pdf
    charts = extract_charts(content, "POL-OPS-099", "1.0")
    assert len(charts) == 10 and [chart.page for chart in charts] == list(range(1, 11))

    reader = StandInReader(replies)
    results = process_charts(charts, reader)
    assert set(reader.media_types) == {"image/png"}

    verified = [r for r in results if r.status == "verified"]
    held = {r.chart.page: r.reasons for r in results if r.status == "needs_review"}
    assert len(verified) == 7
    assert sorted(held) == [8, 9, 10]
    assert any("target = 95 is not stated on page 8" in reason for reason in held[8])
    assert any("Azure = 7.5 is not stated on page 9" in reason for reason in held[9])
    assert held[9] == ["Azure = 7.5 is not stated on page 9"]  # AWS 4.5 did match
    assert held[10] == ["page 10 states no numbers to check the chart against"]


def test_only_checked_or_approved_charts_reach_the_index(pdf, tmp_path):
    content, replies = pdf
    store = Store()
    results = apply_reviews(
        process_charts(extract_charts(content, "POL-OPS-099", "1.0"), StandInReader(replies)),
        store,
    )
    queued = store.chart_reviews("needs_review")
    assert [item["page"] for item in queued] == [8, 9, 10]

    document = with_charts(guideline(), results)
    assert document.content_hash != guideline().content_hash
    chart_passages = [b.text for b in document.blocks if b.kind == "paragraph" and b.page]
    assert len(chart_passages) == 7
    assert all("#page=" in text for text in chart_passages)
    assert not any("utilisation target" in text for text in chart_passages)

    admin = Principal(user_id="eval", role="admin", scope=DataScope(all_data=True))
    knowledge = build_knowledge_base([document])
    found = knowledge.service.search(
        admin, SearchRequest(query="tagging compliance by institution"), date(2026, 6, 1)
    )
    assert found.passages and found.passages[0].section_path[-1].startswith("Chart on page 1")
    missing = knowledge.service.search(
        admin, SearchRequest(query="savings plan utilisation target floor"), date(2026, 6, 1)
    )
    assert not any("page 8" in " ".join(p.section_path) for p in missing.passages)

    # A person approves page 10 (no numbers on the page, but the chart is right) and
    # rejects page 8. The next run indexes the approved one only.
    by_page = {item["page"]: item["chart_id"] for item in queued}
    store.decide_chart(by_page[10], approve=True, reviewer="ada.admin", note="checked")
    store.decide_chart(by_page[8], approve=False, reviewer="ada.admin")
    again = apply_reviews(
        process_charts(extract_charts(content, "POL-OPS-099", "1.0"), StandInReader(replies)),
        store,
    )
    pages = sorted(r.chart.page for r in again if r.indexable)
    assert pages == [1, 2, 3, 4, 5, 6, 7, 10]
    assert [item["page"] for item in store.chart_reviews("needs_review")] == [9]


def chart(page_text: str) -> ChartImage:
    return ChartImage("POL-X", "1.0", 1, "im1", b"", page_text)


def test_cost_charts_bad_replies_and_invented_takeaways_are_held_back():
    reply = {
        "title": "Monthly spend by cloud",
        "category": "cloud",
        "unit": "SGD",
        "values": [{"label": "AWS", "value": 1200}],
        "takeaway": "AWS was the largest.",
    }
    _, reasons = verify(chart("AWS 1,200"), json.dumps(reply))
    assert reasons == ["the chart shows cost figures, which are never indexed from documents"]

    description, reasons = verify(chart("x 1"), "Here is the chart: a bar chart.")
    assert description is None and "not a valid chart description" in reasons[0]

    reply = {**reply, "unit": "%", "takeaway": "AWS reached 99 percent."}
    _, reasons = verify(chart("AWS 1,200"), json.dumps(reply))
    assert reasons == ["the takeaway states 99, which is not one of the values"]


def test_a_read_that_fails_is_queued_not_dropped():
    class Broken:
        model_id = "broken"

        def read(self, image, media_type):
            raise TimeoutError

    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="PNG")
    item = ChartImage("POL-X", "1.0", 3, "im", buffer.getvalue(), "x 1")
    (result,) = process_charts([item], Broken())
    assert result.status == "needs_review" and result.reasons == ["reading failed: TimeoutError"]
    store = Store()
    apply_reviews([result], store)
    with pytest.raises(ValueError):  # nothing readable to approve
        store.decide_chart(item.chart_id, approve=True, reviewer="ada.admin")


def test_the_claude_reader_sends_the_image_and_returns_the_text():
    class Messages:
        def create(self, **request):
            self.request = request
            return {"content": [{"type": "text", "text": '{"title": "t"}'}]}

    class Client:
        messages = Messages()

    reader = ClaudeChartReader(Client())
    assert reader.read(b"\x89PNGdata", "image/png") == '{"title": "t"}'
    content = Client.messages.request["messages"][0]["content"]
    assert content[0]["source"]["media_type"] == "image/png"
    assert "temperature" not in Client.messages.request
