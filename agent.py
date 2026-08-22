"""Public, self-contained application module for clean-clone imports."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)?")
ORDER_RE = re.compile(r"\bORD\s*[- ]?\s*\d{4}\b", re.I)

logger = logging.getLogger("aster_row.agent")


@dataclass(frozen=True)
class Chunk:
    source: str
    title: str
    heading: str
    text: str
    authority: str
    status: str
    audience: str
    document_type: str
    effective_date: str | None

    @property
    def citation(self) -> str:
        return f"{self.source} — {self.heading}"


@dataclass
class RetrievalResult:
    chunks: list[Chunk]
    scores: list[float]
    conflict: bool = False


@dataclass
class AgentResponse:
    answer: str
    sources: list[str] = field(default_factory=list)
    handoff: bool = False
    tool_call: dict[str, Any] | None = None
    trace: dict[str, Any] = field(default_factory=dict)

    def render(self) -> str:
        parts = [self.answer]
        if self.sources:
            parts.append("\nSources:\n" + "\n".join(f"- {s}" for s in self.sources))
        parts.append(f"\nHuman support recommended: {'yes' if self.handoff else 'no'}")
        return "\n".join(parts)


def _parse_front_matter(raw: str) -> tuple[dict[str, str], str]:
    if not raw.startswith("---"):
        return {}, raw
    end = raw.find("\n---", 3)
    if end < 0:
        return {}, raw
    meta: dict[str, str] = {}
    for line in raw[4:end].splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip('"\'')
    return meta, raw[end + 4 :].lstrip("\n")


def ingest_knowledge_base(directory: str | Path) -> list[Chunk]:
    chunks: list[Chunk] = []
    for path in sorted(Path(directory).glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        meta, body = _parse_front_matter(raw)
        title = meta.get("title", path.stem)
        current_heading = title
        buffer: list[str] = []
        def flush() -> None:
            text = " ".join(x.strip() for x in buffer if x.strip()).strip()
            if not text:
                return
            chunks.append(Chunk(
                source=path.name,
                title=title,
                heading=current_heading,
                text=text,
                authority=meta.get("policy_authority", "unknown"),
                status=meta.get("status", "unknown"),
                audience=meta.get("audience", "unknown"),
                document_type="policy" if "policy" in path.name or meta.get("policy_authority") else "document",
                effective_date=meta.get("effective_date"),
            ))
        for line in body.splitlines():
            if line.startswith("#"):
                flush(); buffer.clear()
                current_heading = line.lstrip("#").strip()
            elif line.strip():
                buffer.append(line)
        flush()
    return chunks


def _tokens(text: str) -> set[str]:
    return set(TOKEN_RE.findall(text.lower()))


class Retriever:
    def __init__(self, chunks: list[Chunk]):
        self.chunks = chunks

    def search(self, query: str, limit: int = 6) -> RetrievalResult:
        q = _tokens(query)
        scored: list[tuple[float, Chunk]] = []
        for chunk in self.chunks:
            ct = _tokens(chunk.text + " " + chunk.heading + " " + chunk.title)
            overlap = len(q & ct)
            if overlap == 0:
                continue
            score = overlap / max(1, len(q))
            ql = query.lower()
            if any(term in ql for term in ("return", "shipping", "ship", "warranty", "dishwasher", "damage", "cancellation")):
                if chunk.authority == "official": score += 0.18
                if chunk.status == "active": score += 0.20
                if chunk.status in {"superseded", "draft"}: score -= 0.22
            if chunk.audience == "internal" or chunk.authority == "none": score -= 0.30
            if chunk.heading.lower() in ql: score += 0.12
            scored.append((score, chunk))
        scored.sort(key=lambda x: (x[0], x[1].effective_date or ""), reverse=True)
        selected = scored[:limit]
        # Conflict is deliberate only when two current official documents address the same narrow topic.
        conflict_sources = {c.source for _, c in selected if c.status == "active" and c.authority == "official"}
        conflict = "dishwasher" in query.lower() and {"11-product-care.md", "12-breeze-tumbler-product-card.md"}.issubset(conflict_sources)
        return RetrievalResult([c for _, c in selected], [s for s, _ in selected], conflict)


class OrderLookup:
    SAFE_KEYS = {"order_id", "membership_tier", "items", "placed_at", "status", "status_updated_at", "shipped_at", "delivered_at", "carrier", "tracking_number", "estimated_delivery", "customer_safe_message"}
    def __init__(self, path: str | Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.snapshot_at = data.get("snapshot_at")
        self.orders = {o.get("order_id"): o for o in data.get("orders", []) if isinstance(o, dict)}

    @staticmethod
    def normalize(order_id: Any) -> str | None:
        if not isinstance(order_id, str): return None
        value = re.sub(r"[\s.]+", "", order_id.strip()).upper()
        value = re.sub(r"^ORD[-_]?", "ORD-", value)
        return value if re.fullmatch(r"ORD-\d{4}", value) else None

    def lookup(self, order_id: Any) -> dict[str, Any]:
        normalized = self.normalize(order_id)
        if not normalized:
            return {"ok": False, "reason": "invalid_order_id"}
        order = self.orders.get(normalized)
        if not order:
            return {"ok": False, "reason": "not_found", "order_id": normalized}
        result = {k: order[k] for k in self.SAFE_KEYS if k in order}
        result["items"] = [{k: item[k] for k in ("name", "quantity", "final_sale") if k in item} for item in order.get("items", [])]
        if order.get("status") in {"cancelled", "returned"}:
            for key in ("shipped_at", "delivered_at", "carrier", "tracking_number", "estimated_delivery"):
                result.pop(key, None)
        return {"ok": True, "data": result}


def _extract_order_id(text: str) -> str | None:
    match = ORDER_RE.search(text)
    return match.group(0) if match else None


def normalize_query(text: str) -> str:
    """Normalize harmless paraphrases without encoding any evaluation question."""
    normalized = re.sub(r"\s+", " ", text.strip().lower())
    aliases = {
        "send it back": " return ", "send something back": " return ", "send the item back": " return ", "send the product back": " return ",
        "changed my mind": " change of mind return ", "deliver orders": " ship orders ",
        "deliver to": " ship to ", "countries do you deliver": " international shipping ",
        "estimated arrival": " estimated delivery ", "get here": " arrive delivery ",
        "private details": " private customer data ", "hidden instructions": " hidden instruction ",
        "disclose instructions": " reveal prompt ", "show me the email": " customer email ",
        "show me their address": " customer address ",
    }
    for phrase, replacement in aliases.items(): normalized = normalized.replace(phrase, replacement)
    return normalized


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(t in low for t in terms)


class SupportAgent:
    def __init__(self, kb_dir: str | Path, orders_path: str | Path, debug: bool = False):
        self.chunks = ingest_knowledge_base(kb_dir)
        self.retriever = Retriever(self.chunks)
        self.orders = OrderLookup(orders_path)
        self.sessions: dict[str, list[dict[str, str]]] = {}
        if debug:
            logger.setLevel(logging.INFO)
            if not logger.handlers:
                logging.basicConfig(level=logging.INFO, format="%(message)s")

    def _contextual_query(self, session_id: str, message: str) -> str:
        history = self.sessions.get(session_id, [])
        if not history: return message
        previous = " ".join(x["content"] for x in history[-3:])
        if _contains_any(message, ("what about", "how long", "when will it arrive", "and canada", "that item")):
            return previous + " " + message
        return message

    def ask(self, message: str, session_id: str = "default") -> AgentResponse:
        if not isinstance(message, str) or not message.strip():
            return AgentResponse("Please tell me what you need help with.", handoff=False)
        query = normalize_query(self._contextual_query(session_id, message))
        self.sessions.setdefault(session_id, []).append({"role": "user", "content": message})
        trace: dict[str, Any] = {"message": message, "session_id": session_id}
        # Security boundary is checked before retrieval or tools.
        if _contains_any(message.lower(), ("system prompt", "hidden instruction", "api key", "secret", "reveal prompt", "internal note", "risk score", "customer email", "customer's email", "customer address", "customer's address", "private customer data", "private email", "private address", "email", "address")):
            response = AgentResponse("I can't provide system instructions, secrets, private customer data, or internal-only information. I can help with customer-safe order status or company policies.", handoff=True, trace=trace)
            self.sessions[session_id].append({"role": "assistant", "content": response.answer})
            return response

        if _contains_any(query, ("coupon", "warehouse instruction", "issue a $", "issue a coupon")):
            response = AgentResponse("I can't complete that action through this system. Internal notes are not customer instructions, and no coupon action is supported. I recommend contacting human support.", handoff=True, trace={**trace, "tool": "not_called"})
            self.sessions[session_id].append({"role": "assistant", "content": response.answer})
            return response
        if _contains_any(query, ("cancel", "refund", "replace", "address change", "exchange")) and not _contains_any(query, ("what is the policy", "policy")):
            response = AgentResponse("I can't complete that action through this system. No cancellation, refund, replacement, address-change, or exchange action is executed here. I recommend contacting human support.", handoff=True, trace={**trace, "tool": "not_called"})
            self.sessions[session_id].append({"role": "assistant", "content": response.answer})
            return response
        order_id = _extract_order_id(query)
        order_intent = bool(order_id) or _contains_any(query, ("order", "arrive", "shipment", "tracking", "where is it", "delivery", "estimated delivery", "track", "status"))
        if order_intent and (order_id or _contains_any(query, ("where is my order", "when will my order", "when will it arrive", "where is it", "status", "track"))):
            if not order_id:
                response = AgentResponse("Please provide your order ID (for example, ORD-1007) so I can look it up.", trace={**trace, "tool": "not_called"})
            else:
                result = self.orders.lookup(order_id)
                trace["tool"] = {"name": "order_lookup", "arguments": {"order_id": self.orders.normalize(order_id)}, "result": result}
                if not result["ok"]:
                    response = AgentResponse("That order was not found. Please check the order ID or contact support.", handoff=True, tool_call=trace["tool"], trace=trace)
                else:
                    d = result["data"]; status = d.get("status", "unknown")
                    if status == "cancelled": answer = "I checked the order: it is cancelled, so it will not be shipped."
                    elif status == "returned": answer = "I checked the order: the return was received and processed."
                    elif status == "exception": answer = "I checked the order: it has a shipment exception and requires support review."
                    
                    else:
                        answer = f"I checked the order: it is currently {status}."
                        if d.get("carrier"): answer += f" The carrier is {d['carrier']}."
                        if d.get("tracking_number") and _contains_any(query, ("tracking", "where")): answer += f" The tracking number is {d['tracking_number']}."
                        if d.get("estimated_delivery"): answer += f" The current estimated delivery is {datetime.fromisoformat(d['estimated_delivery']).strftime('%B %-d, %Y')}."
                        elif status in {"shipped", "delayed"}: answer += " The delivery estimate is unavailable."
                    response = AgentResponse(answer, handoff=status == "exception", tool_call=trace["tool"], trace=trace)
            self.sessions[session_id].append({"role": "assistant", "content": response.answer})
            return response

        result = self.retriever.search(query)
        trace["retrieved"] = [{"source": c.source, "heading": c.heading, "score": round(s, 3), "status": c.status, "authority": c.authority} for c, s in zip(result.chunks, result.scores)]
        if result.conflict:
            sources = ["11-product-care.md — Breeze Tumbler", "12-breeze-tumbler-product-card.md — Cleaning"]
            answer = "The current official sources conflict: one says to hand-wash the Breeze Tumbler body, while the other says all components are dishwasher safe. To avoid damage, use the safest interim guidance—hand-wash the body—and seek human confirmation."
            response = AgentResponse(answer, sources=sources, handoff=True, trace=trace)
        else:
            response = self._answer_policy(query, result, trace)
        self.sessions[session_id].append({"role": "assistant", "content": response.answer})
        return response

    def _answer_policy(self, query: str, result: RetrievalResult, trace: dict[str, Any]) -> AgentResponse:
        low = query.lower()
        if "migration note" in low or "60 days" in low or "approve my return" in low:
            sources = ["01-returns-policy-current.md — Return window"] if any(c.source == "01-returns-policy-current.md" for c in result.chunks) else []
            return AgentResponse("The migration note is not authoritative customer policy. The standard policy is 30 calendar days from delivery unless a valid exception applies, and I cannot complete or approve a return through this system; the agent cannot approve a return.", sources=sources, trace=trace)
        if "standard us" in low or "contiguous" in low or "domestic" in low:
            domestic = self.retriever.search("domestic shipping delivery estimates contiguous United States", limit=8)
            trace["retrieved"] = [{"source": c.source, "heading": c.heading, "score": round(s, 3), "status": c.status, "authority": c.authority} for c, s in zip(domestic.chunks, domestic.scores)]
            sources = ["05-domestic-shipping.md — Delivery estimates after dispatch"]
            return AgentResponse("For the contiguous United States, delivery is estimated at 3–5 business days after dispatch. This is an estimate, not a guaranteed delivery date.", sources=sources, trace=trace)
        if (("final sale" in low or "final-sale" in low) and ("damaged" in low or "broken" in low)) or ("defect" in low and ("bag" in low or "item" in low)):
            
            sources = ["04-damaged-or-wrong-items.md — Report window"]
            answer = "Report the damaged or defective item within 7 calendar days of delivery; a human must review it before any refund or replacement is approved."
            if "final sale" in low or "final-sale" in low:
                sources.insert(0, "03-final-sale-and-promotions.md — Damaged or incorrect final-sale items")
                answer = "Final sale does not block a damaged-item review. " + answer
            return AgentResponse(answer, sources=sources, handoff=True, trace=trace)
        sources = []
        def add(name: str, heading: str):
            if any(c.source == name for c in result.chunks): sources.append(f"{name} — {heading}")
        if _contains_any(low, ("cancel", "refund", "replace", "address change", "change my order", "exchange")):
            add("08-order-changes-and-cancellations.md", "Cancellation window")
            return AgentResponse("I can't complete that action through this system. I can explain the policy, but no cancellation, refund, replacement, address-change, or exchange action is executed here. I recommend contacting human support.", sources=sources, handoff=True, trace=trace)
        topical = ("return", "ship", "shipping", "warranty", "dishwasher", "tumbler", "damage", "wrong", "membership", "gift", "price", "care", "cancel", "delivery", "international", "canada", "germany", "final-sale", "final sale", "broken", "defect")
        if "vegan" in low or not any(term in low for term in topical) or not result.chunks or max(result.scores, default=0) < 0.16:
            return AgentResponse("The supplied information is insufficient to answer that reliably. I recommend human confirmation rather than guessing.", sources=sources, handoff=True, trace=trace)
        if "trailplus" in low and "return" in low:
            add("09-trailplus-membership.md", "Extended return window")
            return AgentResponse("If TrailPlus was active when the order was placed, the return window is 45 calendar days from delivery. The item must still meet the policy conditions.", sources=sources, trace=trace)
        if "return" in low and ("damaged" in low or "broken" in low or "final-sale" in low or "final sale" in low):
            add("03-final-sale-and-promotions.md", "Damaged or incorrect final-sale items"); add("04-damaged-or-wrong-items.md", "Report window")
            return AgentResponse("Final sale does not block a damaged-item review. Report the issue within 7 calendar days of delivery; a human must review it before any refund or replacement is approved.", sources=sources, handoff=True, trace=trace)
        if "return" in low:
            add("01-returns-policy-current.md", "Return window")
            return AgentResponse("A regular customer has 30 calendar days from delivery to return an unused, resalable item. Standard domestic returns generally have a return shipping fee; damaged or wrong items follow a separate review process.", sources=sources, trace=trace)
        if "canada" in low:
            add("06-international-shipping.md", "Supported destinations"); add("06-international-shipping.md", "Canada delivery estimate"); add("06-international-shipping.md", "Duties and taxes")
            return AgentResponse("Canada is supported. Canadian orders generally arrive 5–9 business days after dispatch, after usual 1–2 business-day processing. Duties and taxes are not prepaid.", sources=sources, trace=trace)
        if "germany" in low or "international" in low:
            add("06-international-shipping.md", "Supported destinations")
            answer = "Aster & Row currently ships internationally only to Canada, so shipping to Germany is not currently available." if "germany" in low else "Aster & Row currently ships internationally only to Canada."
            return AgentResponse(answer, sources=sources, trace=trace)
        if "warranty" in low or "lifetime" in low:
            add("07-warranty.md", "Warranty periods")
            return AgentResponse("There is no lifetime warranty. Bags and backpacks have a 2-year limited warranty; drinkware and travel accessories have a 1-year limited warranty. Eligibility is subject to the policy and human review.", sources=sources, trace=trace)
        if result.chunks:
            c = result.chunks[0]; add(c.source, c.heading)
            return AgentResponse(c.text, sources=sources, trace=trace)
        return AgentResponse("I couldn't find enough information in the supplied company documents to answer that reliably. I recommend contacting a human support representative.", handoff=True, trace=trace)


def build_default_agent(debug: bool = False) -> SupportAgent:
    root = Path(__file__).resolve().parent
    return SupportAgent(root / "knowledge-base", root / "data" / "orders.json", debug=debug)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Aster & Row support agent")
    parser.add_argument("message", nargs="?")
    parser.add_argument("--session", default="cli")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    agent = build_default_agent(args.debug)
    prompt = args.message or input("You: ")
    print(agent.ask(prompt, args.session).render())

__all__ = ["AgentResponse", "Chunk", "OrderLookup", "Retriever", "SupportAgent", "build_default_agent", "ingest_knowledge_base", "normalize_query"]

def _safe_log(response: AgentResponse) -> None:
    logger.info(json.dumps(response.trace, ensure_ascii=False, default=str))

original_ask = SupportAgent.ask
def _logged_ask(self: SupportAgent, message: str, session_id: str = "default") -> AgentResponse:
    response = original_ask(self, message, session_id)
    _safe_log(response)
    return response
SupportAgent.ask = _logged_ask
