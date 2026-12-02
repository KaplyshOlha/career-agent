"""Career Agent — Databricks App (Streamlit).

Tabs:
  • Paste vacancy — tailor the experience bank to a vacancy (same agent as notebooks/02_tailor_cv)
  • New matches   — vacancies scored by the daily job (notebooks/04_find_vacancies);
                    "Tailor my CV" on a match opens Paste vacancy with its text filled in
  • Experience bank — upload / paste your own bank (JSON), validated and stored per user
                      in workspace.career_agent.user_banks; falls back to the shared experience_bank
  • Settings      — per-user job-search preferences, stored in workspace.career_agent.preferences
"""
import json
import os
import sys

import streamlit as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import db  # noqa: E402
from career_agent.bank import normalize, problems  # noqa: E402
from career_agent.config import SAMPLE_BANK_PATH  # noqa: E402
from career_agent.agent import build_cv_layout, render_cv_text, render_markdown, tailor_to_vacancy  # noqa: E402
from career_agent.llm import PROVIDERS  # noqa: E402

st.set_page_config(page_title="Career Agent", page_icon="🧭", layout="wide")


def current_user() -> str:
    """Databricks Apps put the signed-in user's email into this header."""
    try:
        return st.context.headers.get("X-Forwarded-Email") or "local-user"
    except Exception:
        return "local-user"


@st.cache_data(ttl=300, show_spinner=False)
def cached_bank(user_email: str) -> tuple[list[dict], str]:
    return db.load_bank(user_email)


def lines(text: str) -> list[str]:
    """Text area / comma input -> clean list."""
    return [x.strip() for x in text.replace(",", "\n").splitlines() if x.strip()]


user = current_user()
if "prefs" not in st.session_state:
    try:
        st.session_state.prefs = db.get_prefs(user)
    except Exception as e:  # table missing / no permissions -> still let the user work
        st.session_state.prefs = db.default_prefs()
        st.session_state.prefs_error = str(e)
prefs = st.session_state.prefs

st.title("🧭 Career Agent")
st.caption(f"Signed in as **{user}**")

# st.tabs can't be switched from code, so pages are a horizontal radio bound to session_state:
# the "Tailor my CV" button on a match sets the page and the vacancy text before the rerun.
PAGE_VAC, PAGE_MATCHES, PAGE_BANK, PAGE_SETTINGS = (
    "📝 Paste vacancy", "🔔 New matches", "📚 Experience bank", "⚙️ Settings")
st.session_state.setdefault("page", PAGE_VAC)
page = st.radio("Page", [PAGE_VAC, PAGE_MATCHES, PAGE_BANK, PAGE_SETTINGS], key="page",
                horizontal=True, label_visibility="collapsed")
st.divider()


def open_in_tailor(m: dict) -> None:
    """Button callback: put the match's vacancy into the Paste vacancy page and switch to it."""
    head = " · ".join(x for x in [m.get("title"), m.get("company"), m.get("location")] if x)
    body = (m.get("description") or "").strip() or (
        "(Full text is not stored for this vacancy - paste it from the link.)")
    st.session_state.vacancy_text = f"{head}\n{m.get('url', '')}\n\n{body}"
    st.session_state.page = PAGE_VAC
    st.session_state.pop("last", None)  # old result belongs to another vacancy


def show_gaps(res: dict) -> None:
    """What is missing for a 10/10 fit - shown right under the score, before the bullets."""
    gaps = res.get("gaps") or []
    score = res.get("fit_score", "?")
    if not gaps:
        st.success(f"Fit {score}/10 - no missing requirements found in your experience bank.")
        return
    with st.container(border=True):
        st.markdown(f"#### ⚠️ What's missing for 10/10 (now {score}/10)")
        for g in gaps:
            note = f" — {g['note']}" if g.get("note") else ""
            st.markdown(f"- **{g.get('requirement', '?')}**{note}")
        st.caption("Not in your experience bank. If you do have this experience, add it to the bank "
                   "and run the agent again; otherwise it's worth covering in a cover letter or learning.")


# ------------------------------------------------------------------ Paste vacancy --
if page == PAGE_VAC:
    vacancy = st.text_area("Vacancy text", height=260, key="vacancy_text",
                           placeholder="Paste the full job description (any language)…")
    provider = prefs.get("llm_provider") or "databricks"
    model = prefs.get("llm_model") or PROVIDERS.get(provider, PROVIDERS["databricks"])["model"]
    st.caption(f"Model: `{provider}` / `{model}` · change it in ⚙️ Settings")

    if st.button("Tailor my CV", type="primary", disabled=not vacancy.strip()):
        try:
            with st.spinner("Loading experience bank…"):
                bank, _ = cached_bank(user)
            with st.spinner("Agent at work: requirements → selection → recruiter review (≈30–60 s)…"):
                out = tailor_to_vacancy(vacancy, bank, llm=provider, model=model)
                layout = build_cv_layout(out, bank, vacancy)
            st.session_state.last = {"out": out, "layout": layout, "bank": bank, "vacancy": vacancy}
        except Exception as e:
            st.error(f"Agent failed: {e}")

    last = st.session_state.get("last")
    if last:
        out, layout, bank = last["out"], last["layout"], last["bank"]
        res = out["result"]
        c1, c2, c3 = st.columns(3)
        c1.metric("Fit score", f"{res.get('fit_score', '?')}/10")
        c2.metric("Bullets", sum(len(e.get("bullets", [])) for es in layout["sections"].values() for e in es))
        c3.metric("Validation issues", len(out["issues"]))
        show_gaps(res)

        left, right = st.columns([3, 2])
        with left:
            st.markdown(render_markdown(out, bank, show_gaps=False))
        with right:
            st.subheader("CV layout")
            st.caption("Same order and shape as the Canva template")
            st.code(render_cv_text(layout), language=None)
            req = out["requirements"]
            fname = f"{req.get('company', 'vacancy')}-{req.get('title', '')}".strip("-").replace(" ", "_")
            st.download_button(
                "⬇️ Download JSON (for Canva)",
                data=json.dumps({"vacancy": last["vacancy"], "agent_output": out, "cv_layout": layout},
                                ensure_ascii=False, indent=2),
                file_name=f"{fname}.json", mime="application/json")

# -------------------------------------------------------------------- New matches --
elif page == PAGE_MATCHES:
    matches = db.load_matches(user)
    if matches is None:
        st.info("No matches yet. Run `notebooks/04_find_vacancies` (or schedule it daily): it fetches DOU / Djinni, "
                "filters by your ⚙️ Settings and scores each vacancy against your experience bank.")
    elif not matches:
        st.write("No matches yet for your account.")
    else:
        min_score = st.slider("Minimum fit score", 1, 10, 6)
        rows = [m for m in matches if (m.get("score") or 0) >= min_score]
        st.caption(f"{len(rows)} of {len(matches)} scored vacancies · newest first")
        for m in rows:
            with st.container(border=True):
                c1, c2 = st.columns([5, 1])
                c1.markdown(f"**[{m['title']}]({m['url']})** · {m.get('company') or ''} · "
                            f"{m.get('location') or ''} · _{m['source']}_")
                c1.write(m.get("reason") or "")
                matched = db.as_list(m.get("matched"))
                gaps = db.as_list(m.get("gaps"))
                if matched:
                    c1.caption("✅ " + " · ".join(matched))
                if gaps:
                    c1.caption("⚠️ gaps: " + " · ".join(gaps))
                c2.metric("Fit", f"{m['score']}/10")
                c2.button("✍️ Tailor my CV", key=f"tailor_{m['url']}", on_click=open_in_tailor, args=(m,),
                          use_container_width=True)

# ---------------------------------------------------------------- Experience bank --
elif page == PAGE_BANK:
    st.subheader("Your experience bank")
    st.caption("One item = one achievement (STAR). The agent only uses facts from here. "
               "Your uploaded bank is private to your account and used by the app and the daily job.")
    try:
        current, source = cached_bank(user)
    except Exception as e:
        current, source = [], "error"
        st.warning(f"Could not load the bank: `{str(e)[:300]}`")
    own = source == "uploaded"
    st.info(f"Now using: **{'your uploaded bank' if own else 'the shared bank `' + db.BANK_TABLE + '`'}** "
            f"· {len(current)} items")

    c1, c2, c3 = st.columns(3)
    c1.download_button("⬇️ Download current bank", json.dumps(current, ensure_ascii=False, indent=2, default=str),
                       file_name="experience_bank.json", mime="application/json", disabled=not own,
                       help="Your uploaded bank: edit it locally and upload it back. "
                            "The shared bank is not downloadable from the app.")
    with open(SAMPLE_BANK_PATH, encoding="utf-8") as f:
        c2.download_button("⬇️ Download template (sample)", f.read(),
                           file_name="experience_bank.sample.json", mime="application/json")
    if own and c3.button("🗑️ Delete my uploaded bank", help="Go back to the shared bank"):
        try:
            db.delete_user_bank(user)
            cached_bank.clear()
            st.session_state.pop("last", None)
            st.rerun()
        except Exception as e:
            st.error(f"Could not delete: {e}")

    st.markdown("#### Upload or paste")
    up = st.file_uploader("JSON file (array of items)", type=["json"])
    pasted = st.text_area("…or paste JSON here", height=200, placeholder='[{"id": "ACM-01", "type": "work", ...}]')
    raw = up.getvalue().decode("utf-8-sig") if up else pasted.strip()

    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
                parsed = parsed["items"]
            errs = problems(parsed)
        except json.JSONDecodeError as e:
            parsed, errs = None, [f"Not valid JSON: {e}"]
        if errs:
            st.error("Fix these before saving:\n\n" + "\n".join(f"- {x}" for x in errs))
        else:
            items = normalize(parsed)
            new_ids = {i["id"] for i in items}
            old_ids = {i.get("id") for i in current}
            st.success(f"✅ Valid: {len(items)} items · {len(new_ids - old_ids)} new, "
                       f"{len(old_ids - new_ids)} removed vs. what you use now")
            st.dataframe([{k: i[k] for k in ("id", "type", "role", "company", "period", "action", "cv_bullet")}
                          for i in items], use_container_width=True, hide_index=True)
            if st.button("💾 Save as my experience bank", type="primary"):
                try:
                    db.save_user_bank(user, items)
                    cached_bank.clear()
                    st.session_state.pop("last", None)  # old CV was built from the previous bank
                    st.success("Saved ✅ The agent and the daily job will use this bank.")
                except Exception as e:
                    st.error(f"Could not save: {e}\n\nRun `notebooks/03_app_setup` to create "
                             f"`{db.USER_BANKS_TABLE}` and grant access.")

    with st.expander("Item fields"):
        st.markdown(
            "- **required**: `id` (unique), `action`\n"
            "- `type`: work / project / education / …; education needs `coursework` (list)\n"
            "- `role`, `company`, `title`, `period`, `domain`, `context`, `result_metric`, `raw_text`, `source`\n"
            "- `skills`: list of strings\n"
            "- `cv_bullet`: your approved one-line bullet, ≤ 90 chars (required if `pin` or `summary` is true)\n"
            "- `pin`: always include · `summary`: goes to the summary block")

# ----------------------------------------------------------------------- Settings --
else:
    st.subheader("Job-search preferences")
    st.caption("Saved per user. Used to filter and score vacancies and to pick the model for the agent.")
    if st.session_state.get("prefs_error"):
        st.warning("Could not load saved settings (showing defaults). "
                   "Run `notebooks/03_app_setup` to create the table and grant access.\n\n"
                   f"`{st.session_state.prefs_error[:300]}`")

    with st.form("settings"):
        c1, c2 = st.columns(2)
        with c1:
            roles = st.text_area("Target roles (one per line)", "\n".join(prefs["target_roles"]), height=120)
            level = st.multiselect("Level", ["intern", "junior", "middle", "senior"],
                                   default=[x for x in prefs["level"] if x in ["intern", "junior", "middle", "senior"]])
            remote = st.checkbox("Remote OK", value=bool(prefs["remote"]))
            cities = st.text_input("Cities (comma-separated)", ", ".join(prefs["cities"]))
            salary = st.number_input("Minimum salary, USD/month (0 = don't filter)", min_value=0, step=100,
                                     value=int(prefs.get("min_salary_usd") or 0))
        with c2:
            stop = st.text_area("Stop words in title (one per line)", "\n".join(prefs["stop_words"]), height=120)
            excl = st.text_input("Excluded industries (comma-separated)", ", ".join(prefs["excluded_industries"]))
            tg = st.text_input("Telegram chat_id for notifications (optional)", prefs.get("telegram_chat_id", ""),
                               help="Message your bot, then open api.telegram.org/bot<TOKEN>/getUpdates to see it.")
            prov_options = list(PROVIDERS)
            prov = st.selectbox("LLM provider", prov_options,
                                index=prov_options.index(prefs["llm_provider"]) if prefs["llm_provider"] in prov_options else 0)
            mdl = st.text_input("Model / endpoint (empty = provider default)", prefs.get("llm_model", ""),
                                help="Databricks: serving endpoint name from the Serving tab.")
        saved = st.form_submit_button("💾 Save settings", type="primary")

    if saved:
        new = {**prefs,
               "target_roles": lines(roles), "level": level, "remote": remote, "cities": lines(cities),
               "min_salary_usd": int(salary) or None, "stop_words": lines(stop),
               "excluded_industries": lines(excl), "telegram_chat_id": tg.strip(),
               "llm_provider": prov, "llm_model": mdl.strip()}
        try:
            db.save_prefs(user, new)
            st.session_state.prefs = new
            st.session_state.pop("prefs_error", None)
            st.success("Saved ✅")
        except Exception as e:
            st.error(f"Could not save: {e}")
