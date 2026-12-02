"""Vacancy -> experience agent: extract requirements, select & rewrite bank items, validate."""
import json
import re

from .llm import chat
from .prompts import EXTRACT_SYSTEM, REVIEW_SYSTEM, SHORTEN_SYSTEM, TAILOR_SYSTEM

# raw_text is intentionally NOT sent to the model: it may hold notes or numbers
# the owner decided not to use in a CV.
PROMPT_FIELDS = ["context", "action", "result_metric"]


def _as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            return [s.strip() for s in v.split(",") if s.strip()]
    return list(v)


def _s(v) -> str:
    """LLM JSON may contain null where we expect text ("bullet": null) -> treat as empty string."""
    return "" if v is None else str(v)


def format_item(r: dict) -> str:
    flags = [f for f in ("summary", "pin") if r.get(f)]
    lines = [f"[{r['id']}] ({r.get('type', '')}{', ' + ', '.join(flags) if flags else ''}) "
             f"{r.get('title', '')} | {r.get('role', '')} @ {r.get('company', '')} | {r.get('period', '')}"]
    lines += [f"  {f}: {r[f]}" for f in PROMPT_FIELDS if r.get(f)]
    if r.get("cv_bullet"):
        lines.append(f"  approved_bullet: {r['cv_bullet']}")
    courses = _as_list(r.get("coursework"))
    if courses:
        lines.append(f"  coursework: {'; '.join(courses)}")
    skills = _as_list(r.get("skills"))
    if skills:
        lines.append(f"  skills: {', '.join(skills)}")
    return "\n".join(lines)


def format_bank(bank: list[dict]) -> str:
    return "\n\n".join(format_item(r) for r in bank)


def parse_json(text: str) -> dict:
    text = re.sub(r"<think>.*?</think>", "", _s(text), flags=re.S)  # Qwen3-style reasoning
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON in model output:\n{text[:500]}")
    return json.loads(text[start:end + 1])


MAX_BULLET_CHARS = 90    # one CV line in the template (96-97 chars already wrapped in EXPERIENCE)
MIN_BULLET_CHARS = 65    # shorter bullets leave half the line empty
MIN_REVIEW_VALUE = 3     # bullets the recruiter review scores below this are removed...
MIN_TOTAL_BULLETS = 10   # ...but never below this many (a one-page CV needs ~10-13 bullets)
NON_BULLET_TYPES = {"skills", "education"}
_ID_TAG = re.compile(r"\s*[\(\[]\s*#?[A-Z]{2,5}-\d{1,3}\s*[\)\]]")

_NUM = re.compile(r"(\d+(?:\.\d+)?)\s*([KkMm])?(?![\w])|(\d+(?:\.\d+)?)")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")


_WORD_NUMS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}


def _numbers(s: str) -> set[float]:
    """Numbers in text; '566,414' -> 566414, '441K' -> 441000, 'three' -> 3."""
    out = {float(v) for w, v in _WORD_NUMS.items() if re.search(rf"\b{w}\b", (s or "").lower())}
    for num, suffix, plain in _NUM.findall(_THOUSANDS.sub("", s or "")):
        v = float(num or plain)
        if suffix:
            v *= 1_000 if suffix.lower() == "k" else 1_000_000
        out.add(v)
    return out


def _unsupported_numbers(bullet: str, source: str) -> list[float]:
    """Numbers in the bullet that are not in the source (rounding like 566,414 -> 566K is allowed)."""
    src = _numbers(source)
    bad = []
    for v in _numbers(bullet):
        if v in src:
            continue
        if v >= 1000 and any(abs(n - v) / v < 0.01 for n in src):  # rounded abbreviation
            continue
        bad.append(v)
    return sorted(bad)


def validate_output(result: dict, bank_by_id: dict) -> list[str]:
    """Cheap hallucination guard: unknown ids + numbers not present in the source item."""
    issues = []
    for item in result.get("selected", []):
        rid = item.get("id")
        if rid not in bank_by_id:
            issues.append(f"Unknown id {rid!r}: {item.get('bullet')}")
            continue
        src = bank_by_id[rid]
        src_text = " ".join(str(src.get(k, "")) for k in ["title", "company", "period", *PROMPT_FIELDS])
        extra = _unsupported_numbers(_s(item.get("bullet")), src_text)
        if extra:
            issues.append(f"[{rid}] numbers not in source: {sorted(extra)} -> {item['bullet']}")
        n = len(_s(item.get("bullet")))
        if n > MAX_BULLET_CHARS:
            issues.append(f"[{rid}] bullet is {n} chars, longer than {MAX_BULLET_CHARS} (won't fit one CV line)")
        elif n < MIN_BULLET_CHARS:
            issues.append(f"[{rid}] bullet is {n} chars, shorter than {MIN_BULLET_CHARS} (leaves the line half empty)")
    for c in result.get("coursework_rejected", []):
        issues.append(f"Coursework {c!r} is not in the bank's course list - removed")
    return issues


def tailor_to_vacancy(vacancy_text: str, bank: list[dict], llm: str = "databricks",
                      model: str | None = None, review: bool = True) -> dict:
    """Select the most relevant bank items and rewrite them for the vacancy.

    Returns: {"requirements": {...}, "result": {"selected": [...], "drop": [...], "gaps": [...], ...},
              "issues": [...]}
    """
    bank_by_id = {r["id"]: r for r in bank}

    req = parse_json(chat(llm, [
        {"role": "system", "content": EXTRACT_SYSTEM},
        {"role": "user", "content": vacancy_text},
    ], model=model, temperature=0.0, max_tokens=1500))

    result = parse_json(chat(llm, [
        {"role": "system", "content": TAILOR_SYSTEM},
        {"role": "user", "content": (
            f"VACANCY REQUIREMENTS (JSON):\n{json.dumps(req, ensure_ascii=False)}\n\n"
            f"VACANCY TEXT:\n{vacancy_text}\n\n"
            f"EXPERIENCE BANK:\n{format_bank(bank)}"
        )},
    ], model=model, temperature=0.2, max_tokens=4000))

    result["selected"] = _clean(result.get("selected", []), bank_by_id)
    result["coursework"], result["coursework_rejected"] = _check_coursework(result.get("coursework"), bank)

    # Step 3: recruiter review - score each bullet's value for THIS vacancy, rewrite or drop weak ones.
    if review:
        result["selected"], result["review"] = review_bullets(
            vacancy_text, req, result["selected"], bank_by_id, llm=llm, model=model)

    # Step 4: models often ignore length limits -> shorten over-long bullets in one extra call.
    # Models can't count characters: retry once with the exact counts, then fall back to the
    # owner-approved bullet of the item (if any). Whatever is still too long is flagged in issues.
    for _ in range(2):
        result["selected"] = shorten_bullets(result["selected"], llm=llm, model=model)
    result["selected"] = [_fallback_to_approved(s, bank_by_id) for s in result["selected"]]

    result["selected"] = sorted(result["selected"], key=lambda x: -int(x.get("relevance", 0) or 0))
    return {"requirements": req, "result": result, "issues": validate_output(result, bank_by_id)}


def shorten_bullets(selected: list[dict], llm: str = "databricks", model: str | None = None) -> list[dict]:
    """Ask the model to shorten bullets longer than MAX_BULLET_CHARS; keep the original
    unless the short version fits the line and keeps every number of the original."""
    long_idx = [i for i, s in enumerate(selected) if len(_s(s.get("bullet"))) > MAX_BULLET_CHARS]
    if not long_idx:
        return selected
    payload = "\n".join(
        f"#{i} ({len(selected[i]['bullet'])} chars, cut at least "
        f"{len(selected[i]['bullet']) - MAX_BULLET_CHARS + 3}): {selected[i]['bullet']}" for i in long_idx)
    try:
        res = parse_json(chat(llm, [
            {"role": "system", "content": SHORTEN_SYSTEM},
            {"role": "user", "content": payload},
        ], model=model, temperature=0.0, max_tokens=1500))
    except Exception:
        return selected
    out = list(selected)
    for r in res.get("bullets", []):
        try:
            i = int(r.get("index"))
        except (TypeError, ValueError):
            continue
        if i not in long_idx:
            continue
        new = _ID_TAG.sub("", _s(r.get("bullet"))).strip().rstrip(".")
        if MIN_BULLET_CHARS <= len(new) <= MAX_BULLET_CHARS and _numbers(out[i]["bullet"]) <= _numbers(new):
            out[i] = {**out[i], "bullet": new, "shortened_from": out[i]["bullet"]}
    return out


def _fallback_to_approved(s: dict, bank_by_id: dict) -> dict:
    """A bullet that is still too long is replaced by the item's approved one-line bullet."""
    approved = bank_by_id.get(s.get("id"), {}).get("cv_bullet")
    if approved and len(_s(s.get("bullet"))) > MAX_BULLET_CHARS:
        return {**s, "bullet": approved, "approved_fallback": True}
    return s


def _course_names(bank: list[dict]) -> list[str]:
    return [c for r in bank if r.get("type") == "education" for c in _as_list(r.get("coursework"))]


def _check_coursework(picked, bank: list[dict]) -> tuple[list[str], list[str]]:
    """Keep only courses that exist in the bank (case-insensitive); fall back to bank order."""
    allowed = {c.lower(): c for c in _course_names(bank)}
    ok, bad = [], []
    for c in _as_list(picked):
        (ok.append(allowed[c.lower()]) if c.lower() in allowed and allowed[c.lower()] not in ok
         else bad.append(c) if c.lower() not in allowed else None)
    if not ok:
        ok = list(allowed.values())
    return ok, bad


def _clean(selected: list[dict], bank_by_id: dict) -> list[dict]:
    """Strip id tags the model may put into bullet text; drop non-CV item types."""
    out = []
    for it in selected or []:
        if not isinstance(it, dict):
            continue
        it["bullet"] = _ID_TAG.sub("", _s(it.get("bullet"))).strip().rstrip(".")
        if bank_by_id.get(it.get("id"), {}).get("type") not in NON_BULLET_TYPES and it["bullet"]:
            out.append(it)
    return out


def _accept_rewrite(draft: str, new: str) -> bool:
    """A rewrite must still fill one CV line and keep every number (fact) of the draft."""
    return (MIN_BULLET_CHARS + 5 <= len(new) <= MAX_BULLET_CHARS
            and _numbers(draft) <= _numbers(new))


def review_bullets(vacancy_text: str, req: dict, selected: list[dict], bank_by_id: dict,
                   llm: str = "databricks", model: str | None = None) -> tuple[list[dict], list[dict]]:
    """LLM-as-recruiter pass. Returns (final bullets, review log)."""
    drafts = "\n\n".join(
        f"#{i} id={s['id']}\nBULLET: {s['bullet']}\nSOURCE ITEM:\n{format_item(bank_by_id[s['id']])}"
        for i, s in enumerate(selected) if s.get("id") in bank_by_id
    )
    try:
        rev = parse_json(chat(llm, [
            {"role": "system", "content": REVIEW_SYSTEM},
            {"role": "user", "content": (
                f"VACANCY REQUIREMENTS (JSON):\n{json.dumps(req, ensure_ascii=False)}\n\n"
                f"VACANCY TEXT:\n{vacancy_text}\n\nDRAFT BULLETS:\n{drafts}"
            )},
        ], model=model, temperature=0.1, max_tokens=3000))
    except Exception as e:  # review is an improvement step; never lose the draft because of it
        return selected, [{"error": f"review failed: {e}"}]

    dropped: list[dict] = []
    by_index = {int(r.get("index", -1)): r for r in rev.get("bullets", []) if str(r.get("index", "")).lstrip("-").isdigit()}
    final, log = [], []
    for i, s in enumerate(selected):
        r = by_index.get(i)
        if r is None:  # reviewer skipped it -> keep the draft
            final.append(s)
            continue
        value = int(r.get("value", 0) or 0)
        log.append({"id": s["id"], "draft": s["bullet"], "value": value, "action": r.get("action"),
                    "final": r.get("bullet"), "reason": r.get("reason")})
        if r.get("action") == "drop" or value < MIN_REVIEW_VALUE:
            dropped.append({**s, "value": value})
            continue
        if r.get("action") == "rewrite" and r.get("bullet"):
            new = _ID_TAG.sub("", _s(r["bullet"])).strip().rstrip(".")
            if _accept_rewrite(s["bullet"], new):
                s = {**s, "bullet": new, "rewritten": True}
            else:
                log[-1]["action"] = "rewrite_rejected"
        final.append({**s, "value": value})

    # The reviewer may not shrink the CV below MIN_TOTAL_BULLETS: restore the best dropped drafts.
    def shown(bullets):  # bullets that will actually appear in the CV (max 2 per entry)
        per_entry: dict = {}
        for b in bullets:
            t = bank_by_id[b["id"]].get("title")
            per_entry[t] = per_entry.get(t, 0) + 1
        return sum(min(2, n) for n in per_entry.values())

    for d in sorted(dropped, key=lambda x: (-x["value"], -int(x.get("relevance", 0) or 0))):
        if shown(final) >= MIN_TOTAL_BULLETS:
            break
        final.append({**d, "restored": True})

    # Safety net: work experience is never removed completely.
    work_ids = {s["id"] for s in selected if bank_by_id[s["id"]].get("type") == "work"}
    if work_ids and not any(s["id"] in work_ids for s in final):
        best = max((s for s in selected if s["id"] in work_ids), key=lambda x: int(x.get("relevance", 0) or 0))
        final.append(best)
    return final, log


def render_markdown(out: dict, bank: list[dict], show_gaps: bool = True) -> str:
    bank_by_id = {r["id"]: r for r in bank}
    req, res = out["requirements"], out["result"]
    md = [f"## {req.get('title', 'Vacancy')} — {req.get('company', '')}",
          f"**Fit: {res.get('fit_score', '?')}/10.** {res.get('fit_summary', '')}", "",
          "### Tailored bullets"]
    for s in res.get("selected", []):
        src = bank_by_id.get(s.get("id"), {})
        tags = [f"[{s.get('id')}] {src.get('title', '?')}", f"relevance {s.get('relevance')}/5",
                f"recruiter value {s.get('value', '–')}/5"]
        if s.get("rewritten"):
            tags.append("rewritten")
        if s.get("restored"):
            tags.append("restored (keeps CV ≥ 10 bullets)")
        if s.get("matched_requirements"):
            tags.append("covers: " + ", ".join(s["matched_requirements"]))
        md.append(f"- {s.get('bullet')}  \n  _{' · '.join(tags)}_")
    if res.get("drop"):
        md += ["", "### Remove for this vacancy"] + [f"- [{d.get('id')}] {d.get('reason')}" for d in res["drop"]]
    if show_gaps and res.get("gaps"):
        md += ["", "### Gaps (not in the bank)"] + \
              [f"- **{g.get('requirement')}** — {g.get('note', '')}" for g in res["gaps"]]
    restored_ids = {x["id"] for x in res.get("selected", []) if x.get("restored")}
    changed = [r for r in res.get("review", []) if r.get("action") in ("rewrite", "rewrite_rejected", "drop") or "error" in r]
    if changed:
        md += ["", "### Recruiter review (changed bullets)"]
        for r in changed:
            if "error" in r:
                md.append(f"- ⚠️ {r['error']}")
            elif r["action"] == "rewrite_rejected":
                md.append(f"- ↩️ [{r['id']}] rewrite rejected (shorter or lost facts), draft kept: {r['draft']}")
            elif r["action"] == "drop" and r["id"] in restored_ids:
                md.append(f"- ↩️ [{r['id']}] reviewer dropped it (value {r['value']}/5: {r.get('reason')}), "
                          f"restored to keep the CV at ≥ 10 bullets")
            elif r["action"] == "drop":
                md.append(f"- ❌ [{r['id']}] value {r['value']}/5 — {r.get('reason')}: ~~{r['draft']}~~")
            else:
                md.append(f"- ✏️ [{r['id']}] {r['draft']} → **{r['final']}** ({r.get('reason')})")
    if out["issues"]:
        md += ["", "### ⚠️ Validation issues"] + [f"- {i}" for i in out["issues"]]
    return "\n".join(md)


# ---------------------------------------------------------------- CV layout --
# Maps bank item types to CV sections (matches the one-page Canva template).
SECTION_BY_TYPE = {
    "work": "EXPERIENCE",
    "project": "PROJECTS", "competition": "PROJECTS", "case": "PROJECTS",
    "leadership": "VOLUNTEERING", "volunteering": "VOLUNTEERING",
}
SECTION_ORDER = ["EXPERIENCE", "PROJECTS", "VOLUNTEERING"]
MAX_BULLETS = {"EXPERIENCE": 3, "PROJECTS": 2, "VOLUNTEERING": 2}  # per entry
MAX_SKILLS = 6
MAX_SKILLS_LINE_CHARS = 100        # "Skills: a | b | c" must fit one CV line
MAX_COURSEWORK_LINE_CHARS = 110    # "Relevant coursework: a, b, c" must fit one CV line


def _fit_skills(skills: list[str]) -> list[str]:
    """Greedy: keep skills in priority order, skip ones that would overflow the line."""
    out = []
    for sk in skills:
        if len(out) >= MAX_SKILLS:
            break
        if len("Skills: " + " | ".join(out + [sk])) <= MAX_SKILLS_LINE_CHARS:
            out.append(sk)
    return out


def _fit_coursework(courses: list[str]) -> list[str]:
    out = []
    for c in courses:
        if len("Relevant coursework: " + ", ".join(out + [c])) <= MAX_COURSEWORK_LINE_CHARS:
            out.append(c)
    return out


def _entry_header(item: dict) -> str:
    if item.get("type") == "work":
        return f"{item.get('role', '')} | {item.get('title', '')}"
    return item.get("title", "")


def _education(out: dict, bank: list[dict]) -> list[dict]:
    """Education is ALWAYS in the CV; only the coursework line is tailored to the vacancy."""
    picked = out["result"].get("coursework") or _course_names(bank)
    edu = []
    for r in bank:
        if r.get("type") != "education":
            continue
        own = [c for c in picked if c in _as_list(r.get("coursework"))] or _as_list(r.get("coursework"))
        edu.append({"header": f"{r.get('title', '')} | {r.get('company', '')}", "period": r.get("period", ""),
                    "coursework": _fit_coursework(own), "ids": [r["id"]]})
    return edu


def build_cv_layout(out: dict, bank: list[dict], vacancy_text: str = "") -> dict:
    """Group selected bullets into CV entries (by item title) and sections.

    Rules applied in code (not left to the LLM):
    - every work entry is shown; education is always shown;
    - in every shown entry, its "summary" item (what the project is about) goes first and its
      "pin" items are always included, using their approved `cv_bullet` if the model skipped them;
    - at most MAX_BULLETS[section] bullets per entry;
    - skills per entry come only from the cited items' own skill lists, vacancy skills first.
    """
    bank_by_id = {r["id"]: r for r in bank}
    vac = vacancy_text.lower()
    entries: dict[str, dict] = {}

    def entry_for(src: dict) -> dict:
        return entries.setdefault(src.get("title", src["id"]), {
            "section": SECTION_BY_TYPE[src["type"]], "header": _entry_header(src),
            "period": src.get("period", ""), "_cands": [], "relevance": 0,
        })

    for s in out["result"].get("selected", []):
        src = bank_by_id.get(s.get("id"))
        if not src or SECTION_BY_TYPE.get(src.get("type")) is None:
            continue
        e = entry_for(src)
        e["_cands"].append({**s})
        e["relevance"] = max(e["relevance"], int(s.get("relevance", 0) or 0))

    # Work entries are always present (fall back to approved bullets of pinned items).
    for r in bank:
        if r.get("type") == "work" and r.get("cv_bullet") and r.get("pin"):
            entry_for(r)

    for title, e in entries.items():
        have = {c["id"] for c in e["_cands"]}
        for r in bank:
            if r.get("title") == title and (r.get("pin") or r.get("summary")) and r["id"] not in have \
                    and r.get("cv_bullet") and SECTION_BY_TYPE.get(r.get("type")):
                e["_cands"].append({"id": r["id"], "bullet": r["cv_bullet"], "relevance": 0, "auto_added": True})

        def rank(c):
            src = bank_by_id[c["id"]]
            return (not src.get("summary"), not src.get("pin"),
                    -int(c.get("value") or 0), -int(c.get("relevance") or 0))
        cands = sorted(e.pop("_cands"), key=rank)[:MAX_BULLETS[e["section"]]]
        e["bullets"] = [{"id": c["id"], "text": c.get("bullet", ""), **({"auto_added": True} if c.get("auto_added") else {})}
                        for c in cands]
        e["ids"] = [c["id"] for c in cands]
        skills = []
        for c in cands:
            for sk in _as_list(bank_by_id[c["id"]].get("skills")):
                if sk not in skills:
                    skills.append(sk)
        e["skills"] = _fit_skills(sorted(skills, key=lambda sk: sk.lower() not in vac))  # stable sort

    sections = {name: [] for name in SECTION_ORDER}
    for e in sorted(entries.values(), key=lambda x: -x["relevance"]):
        if e["bullets"]:
            sections[e["section"]].append(e)

    layout_sections = {k: v for k, v in sections.items() if v}
    edu = _education(out, bank)
    if edu:
        layout_sections["EDUCATION"] = edu
    return {
        "headline": out["requirements"].get("title", ""),
        "sections": layout_sections,
        "drop": out["result"].get("drop", []),
        "gaps": out["result"].get("gaps", []),
        "issues": out["issues"],
    }


def render_cv_text(layout: dict) -> str:
    """Plain text in the order and shape of the CV template (easy to paste or to fill in Canva)."""
    lines = [f"HEADLINE: {layout['headline']}", ""]
    for section, entries in layout["sections"].items():
        lines.append(section)
        for e in entries:
            lines.append(f"{e['header']}    {e['period']}")
            if section == "EDUCATION":
                lines.append(f"  Relevant coursework: {', '.join(e['coursework'])}")
                continue
            lines += [f"  • {b['text']}  [{b['id']}{', approved' if b.get('auto_added') else ''}]"
                      for b in e["bullets"]]
            lines.append(f"  Skills: {' | '.join(e['skills'])}")
        lines.append("")
    return "\n".join(lines)
