# services/orchestrator.py

from __future__ import annotations
import re
from typing import Dict, Any, List, Tuple
from sqlalchemy import text

from app.nlu import extract_structured, llm_extract_with_status
from app.validator import validate_answer
from app.updater import write_answer_and_update
from app.local_chat import generate_text

CHAT_SLANG = True
CHAT_VALUE_ONLY = True
CHAT_DEBUG = False
QUESTION_TONE = True
STYLE_SEEDS = ["warm", "concise", "professional", "recruiter", "supportive"]
# Placeholder that CLI uses to inline the next question inside the same line
NEXT_Q_TOKEN = "<NEXT_Q>"
# Near existing GCC/synonyms
GCC = {"UAE", "KSA", "QAT", "OMN", "BHR", "KWT"}

# FIX: Expanded list to catch "Emiratee", "Saudi Arabian", etc.
GCC_NATIONALITIES = {
    "emirati", "emiratee", "emirates", "uae national", 
    "saudi", "saudi arabian", "ksa national", 
    "qatari", "qatar national",
    "omani", "oman national", 
    "bahraini", "bahrain national", 
    "kuwaiti", "kuwait national"
}

_COUNTRY_SYNONYMS = {
    "united arab emirates": "UAE", "uae": "UAE", "dubai": "UAE", "abu dhabi": "UAE", "sharjah": "UAE", "ajman": "UAE",
    "saudi arabia": "KSA", "saudi": "KSA", "ksa": "KSA", "riyadh": "KSA", "jeddah": "KSA", "dammam": "KSA", "khobar": "KSA",
    "qatar": "QAT", "doha": "QAT",
    "oman": "OMN", "muscat": "OMN",
    "bahrain": "BHR", "manama": "BHR",
    "kuwait": "KWT", "salmiya": "KWT",
    # non-GCC tokens (kept non-triggering)
    "india": "INDIA", "salem": "SALEM", "chennai": "CHENNAI", "bangalore": "BANGALORE", "bengaluru": "BANGALORE",
    "mumbai": "MUMBAI", "delhi": "DELHI", "hyderabad": "HYDERABAD", "pune": "PUNE",
}

GCC_ONLY_KEYS = {
    "work_authorization_ok", "current_visa_status"
}

# Define which profile gaps are compulsory
COMPULSORY_CORE_GAPS = {"profile_name", "profile_email", "profile_phone", "profile_location", "profile_linkedin", "profile_overall_experience"}
COMPULSORY_EDU_GAPS = {"education_degree", "education_institution", "education_grad_year"}
COMPULSORY_EXP_GAPS = {"experience_company", "experience_role", "experience_start_end"}
COMPULSORY_OTHER_GAPS = {"skills", "languages"} # Conditionally compulsory
COMPULSORY_PROJECT_GAPS = {"project_title", "project_description"}
def _ensure_resume(db, user_id: str) -> int:
    """
    Ensures a resume row exists for this user_id, and returns its ID.
    """
    row = db.execute(
        text("SELECT id FROM resumes WHERE user_id=:uid"),
        {"uid": user_id}
    ).fetchone()

    if row:
        return int(row[0])

    new_id = db.execute(
        text("INSERT INTO resumes(user_id) VALUES(:uid) RETURNING id"),
        {"uid": user_id}
    ).fetchone()[0]

    return int(new_id)

def _is_compulsory_gap(base_key: str) -> bool:
    return base_key in (
        COMPULSORY_CORE_GAPS | COMPULSORY_EDU_GAPS | COMPULSORY_EXP_GAPS | COMPULSORY_OTHER_GAPS | COMPULSORY_PROJECT_GAPS
    )

def _normalize_loc_tokens(raw: str) -> List[str]:
    s = (raw or "").replace("\r", " ").replace("\n", " ")
    parts = re.split(r"[;,]+", s)
    out: List[str] = []
    for p in parts:
        t = re.sub(r"[^A-Za-z \-]", "", p).strip().lower()
        if not t:
            continue
        code = _COUNTRY_SYNONYMS.get(t)
        out.append(code if code else t.upper())
    seen, uniq = set(), []
    for t in out:
        if t in seen:
            continue
        seen.add(t); uniq.append(t)
    return uniq

def _get_resume_field(db, user_id: str, col: str):
    row = db.execute(text(f"SELECT {col} FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
    return row[0] if row else None

def _prefers_gcc(db, user_id: str) -> Tuple[bool, List[str]]:
    """
    Strict: return True only if preferred_locations contains an explicit GCC country/city token.
    Empty or India-only always routes to non-GCC.
    """
    pref = _get_resume_field(db, user_id, "preferred_locations") or ""
    toks = _normalize_loc_tokens(pref)
    return any(t in GCC for t in toks), [t for t in toks if t in GCC]

def _is_fresher(db, user_id: str) -> bool:
    """Checks if the user has a placeholder 'fresher' experience record."""
    row = db.execute(text("""
        SELECT 1 FROM experiences e
        JOIN resumes r ON r.id = e.resume_id
        WHERE r.user_id=:uid AND e.company = 'N/A' AND e.role = 'No Professional Experience'
        LIMIT 1
    """), {"uid": user_id}).fetchone()
    return bool(row)

# NEW HELPER: Check nationality
def _is_gcc_national(db, user_id: str) -> bool:
    nat = _get_resume_field(db, user_id, "nationality")
    if not nat:
        return False
    return any(n in nat.lower() for n in GCC_NATIONALITIES)

# NEW HELPER: Check if user is currently INSIDE the GCC
def _is_currently_in_gcc(db, user_id: str) -> bool:
    loc = _get_resume_field(db, user_id, "location") or ""
    toks = _normalize_loc_tokens(loc) # Reuse your existing location normalizer
    return any(t in GCC for t in toks)

def _set_resume_cols(db, user_id: str, updates: Dict[str, Any]):
    rid_row = db.execute(text("SELECT id FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
    if not rid_row:
        rid = db.execute(text("INSERT INTO resumes(user_id) VALUES(:uid) RETURNING id"), {"uid": user_id}).fetchone()[0]
    else:
        rid = int(rid_row[0])
    sets = ", ".join([f"{k}=:{k}" for k in updates.keys()])
    args = {"id": rid, **updates}
    db.execute(text(f"UPDATE resumes SET {sets} WHERE id=:id"), args)

ADVICE_PROMPTS: Dict[str, str] = {
    "profile_overall_experience": (
        "The candidate just provided overall experience. They also asked for ways to increase experience. "
        "Give 3 crisp, actionable tips relevant to job readiness (e.g., hands-on projects, open source, internships, "
        "freelance gigs, certifications). Keep it under 60 words, in bullets, supportive tone."
    ),
    "languages": (
        "The candidate shared languages. If they ask a question, reply with brief guidance on listing proficiency levels "
        "like Native/Fluent/Intermediate/Basic in under 35 words, supportive tone."
    ),
}

ADVICE_TRIGGERS = (
    "how do","how can","how to","what should","what can","tips","advice","guide",
    "suggest","suggestion","could you","can you","please help","pls help","help me","improve","increase",
    "think","do you think","is it good","good program","regarded","well-regarded",
    "should have asked","should ask","better to ask","you should","phrasing",
)
FEEDBACK_TRIGGERS = ("should have asked","should ask","better to ask","you should","could have asked","phrasing","better question","rephrase",)

def _should_side_reply(user_text: str) -> bool:
    s = (user_text or "").lower()
    if "?" in s:
        return True
    return any(tok in s for tok in ADVICE_TRIGGERS)

def _is_feedback(user_text: str) -> bool:
    s = (user_text or "").lower()
    return any(tok in s for tok in FEEDBACK_TRIGGERS)

async def _generate_side_reply(base_key: str, user_text: str, question_prompt: str, mode: str = "redirect") -> str:
    if mode == "append_next":
        instr = ADVICE_PROMPTS.get(base_key) or (
            "Give a brief, supportive one-liner (<=25 words) answering the user's side question. "
            f"Then, in the SAME message, transition to the next question using the placeholder {NEXT_Q_TOKEN}. "
            "IMPORTANT: Do not ask any of your own questions."
        )
        combined_prompt = (
            f"UserQuestion={user_text}\n"
            f"NextQuestionPlaceholder={NEXT_Q_TOKEN}\n"
            f"Task: {instr}\n"
            f"Output format: One or two short sentences max. Your response MUST end by placing {NEXT_Q_TOKEN} where the next question should appear."
        )
        reply = await generate_text(
            f"Return ONLY the message ending with {NEXT_Q_TOKEN}; no extra lines or questions.",
            combined_prompt,
            max_new_tokens=90,
            temperature=0.3,
        )
        return (reply or f"Got it! {NEXT_Q_TOKEN}").strip()

    instr = ADVICE_PROMPTS.get(base_key) or (
        "Give a brief, supportive one-liner (<=25 words) answering the user's side question, "
        "then in the SAME sentence naturally redirect them to answer the requested detail."
    )
    combined_prompt = (
        f"UserQuestion={user_text}\n"
        f"OriginalQuestionNeeded={question_prompt}\n"
        f"Task: {instr}\n"
        "Output format: One flowing sentence that acknowledges their question then smoothly asks for the needed detail. "
        "Example: 'Salem's program is well-regarded! Could you share the city and country for that location?'"
    )
    reply = await generate_text(
        "Return ONLY the flowing sentence with acknowledgment + redirect, no extra lines.",
        combined_prompt,
        max_new_tokens=90,
        temperature=0.3,
    )
    return (reply or "").strip() or f"Got it! {question_prompt}"

FRIENDLY_FALLBACKS: Dict[str, str] = {
    "nationality": "What is your nationality?",
    "notice_period_days": "How many days' notice would you need to join?",
    "preferred_locations": "Which locations should we prioritize?",
    "work_authorization_ok": "Do you currently have valid GCC work authorization?",
    "relocation_ok": "Are you open to relocating within the GCC if needed?",
    "languages": "Which languages do you speak?",
    "language_proficiency": "What is your language proficiency?",
    "current_visa_status": "What is your current visa status?",
    "passport_available": "Do you currently have a valid passport?",
    "profile_name": "What is your full name, as you'd like it shown to clients?",
    "profile_email": "What is your best email for updates?",
    "profile_phone": "What is your primary phone number (with country code)?",
    "profile_location": "Which city and country are you currently in?",
    "profile_linkedin": "Could you share your LinkedIn profile URL?",
    "profile_overall_experience": "How many years of overall experience should we record?",
    "education_degree": "What is your highest degree with specialization?",
    "education_institution": "Which institution did you complete your highest degree at?",
    "education_grad_year": "In which year did you graduate from your highest degree?",
    "education_location": "Which city and country did you study for this education?",
    "education_start": "When did you start this education?",
    "experience_company": "Which company did you work at most recently?",
    "experience_role": "What was your role there?",
    "experience_location": "Which city and country was this role in?",
    "experience_start_end": "When did you start and end this role? (e.g., YYYY-MM to YYYY-MM)",
    "experience_bullets": "Share key responsibilities (one per line or separate with ';').",
    "project_title": "What's a recent project title to showcase?",
    "project_description": "Give a short description of that project.",
    "project_technologies": "Which technologies did you use? (comma-separated)",
    "day_to_day_tasks": "Could you briefly describe your typical work responsibilities? (e.g., 'I develop APIs using Python' or 'I manage team sprints').",
    "salary_combined": "Could you share your current and expected monthly salary?",
    "skills": "What are your top technical skills or tools?"
}

def _load_profile_name(db, user_id: str) -> str:
    row = db.execute(text("SELECT name FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
    return (row[0] if row and row[0] else "there")

def greet_user(db, user_id: str) -> str:
    name = _load_profile_name(db, user_id)
    return f"Hi {name}, I'm Falayn from TeamUp Consultants. Thanks for connecting! Let's take a few moments to complete your profile so we can find the best roles for you."

# ---------- Row helpers ----------
def _exp_rows(db, user_id: str) -> List[Dict[str, Any]]:
    rows = db.execute(text("""
        SELECT e.id, e.company, e.role, e.location, e.start_date_original, e.end_date_original
        FROM experiences e
        JOIN resumes r ON r.id = e.resume_id
        WHERE r.user_id=:uid
        ORDER BY COALESCE(e.end_date_normalized, NOW()) DESC, e.id DESC
    """), {"uid": user_id}).mappings().all()
    return [dict(r) for r in rows]

def _edu_rows(db, user_id: str) -> List[Dict[str, Any]]:
    rows = db.execute(text("""
        SELECT ed.id, ed.degree, ed.institution, ed.location, ed.start_date_original, ed.end_date_original
        FROM educations ed
        JOIN resumes r ON r.id = ed.resume_id
        WHERE r.user_id=:uid
        ORDER BY COALESCE(ed.end_date_normalized, DATE '9999-12-31') DESC, ed.id DESC
    """), {"uid": user_id}).mappings().all()
    return [dict(r) for r in rows]

def _proj_rows(db, user_id: str) -> List[Dict[str, Any]]:
    rows = db.execute(text("""
        SELECT p.id, p.title, p.description
        FROM projects p
        JOIN resumes r ON r.id = p.resume_id
        WHERE r.user_id=:uid
        ORDER BY p.id DESC
    """), {"uid": user_id}).mappings().all()
    return [dict(r) for r in rows]

def _anchor_exp(r: Dict[str, Any]) -> str:
    comp = (r.get("company") or "").strip()
    role = (r.get("role") or "").strip()
    if role and comp:
        return f"{role} at {comp}"
    return comp or role or f"experience #{r.get('id')}"

def _anchor_edu(r: Dict[str, Any]) -> str:
    deg = (r.get("degree") or "").strip()
    inst = (r.get("institution") or "").strip()
    if deg and inst:
        return f"{deg} at {inst}"
    return deg or inst or f"education #{r.get('id')}"

def _anchor_proj(r: Dict[str, Any]) -> str:
    title = (r.get("title") or "").strip()
    return title or f"project #{r.get('id')}"

def _has_language(db, user_id: str) -> bool:
    row = db.execute(text("""
        SELECT 1 FROM languages l
        JOIN resumes r ON r.id = l.resume_id
        WHERE r.user_id=:uid LIMIT 1
    """), {"uid": user_id}).fetchone()
    return bool(row)

def _has_any_skills(db, user_id: str) -> bool:
    row = db.execute(text("""
        SELECT 1
        FROM candidate_skills cs
        JOIN resumes r ON r.id = cs.resume_id
        WHERE r.user_id=:uid
        LIMIT 1
    """), {"uid": user_id}).fetchone()
    return bool(row)

def _is_empty(db, user_id: str, col: str) -> bool:
    row = db.execute(text(f"SELECT {col} FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
    if not row:
        return True
    return (row[0] in (None, ""))

# NEW: load language rows for per-language proficiency prompts
def _lang_rows(db, user_id: str) -> List[Dict[str, Any]]:
    rows = db.execute(text("""
        SELECT l.id, l.language, l.proficiency_level
        FROM languages l
        JOIN resumes r ON r.id = l.resume_id
        WHERE r.user_id=:uid
        ORDER BY l.id
    """), {"uid": user_id}).mappings().all()
    return [dict(r) for r in rows]

def _pending_language_proficiency(db, user_id: str):
    rows = _lang_rows(db, user_id)
    return [r for r in rows if not (r.get("proficiency_level") or "").strip()]

def discover_profile_gaps(db, user_id: str) -> List[Dict[str, Any]]:
    gaps: List[Dict[str, Any]] = []

    # Core fields including preferred_locations first
    core_cols = [
        ("preferred_locations", "preferred_locations"),
        ("profile_name","name"),
        ("profile_email","email"),
        ("profile_phone","phone"),
        ("profile_location","location"),
        ("profile_linkedin","linkedin"),
        ("profile_overall_experience","overall_experience"),
    ]
    for key, col in core_cols:
        if _is_empty(db, user_id, col):
            is_compulsory = _is_compulsory_gap(key) or key == "preferred_locations"
            gaps.append({
                "key": key,
                "text": key.replace("_", " ").title(),
                "type": "text",
                "target_columns": [col],
                "compulsory": is_compulsory
            })

    # Education gaps
    edu_rows = _edu_rows(db, user_id)
    if not edu_rows:
        rid = _ensure_resume(db, user_id)
        new_id = db.execute(text(
            "INSERT INTO educations(resume_id) VALUES(:rid) RETURNING id"
        ), {"rid": rid}).fetchone()[0]

        base_edu_gaps = [
            {"key": f"education_degree@{new_id}", "type": "text",
             "row_table": "educations", "row_id": new_id, "row_col": "degree", "compulsory": True},

            {"key": f"education_institution@{new_id}", "type": "text",
             "row_table": "educations", "row_id": new_id, "row_col": "institution", "compulsory": True},

            {"key": f"education_grad_year@{new_id}", "type": "number",
             "row_table": "educations", "row_id": new_id, "row_col": "end_date_original", "compulsory": True},
        ]

        gaps.extend(base_edu_gaps)
    else:
        for r in edu_rows:
            anchor = _anchor_edu(r)

            if not (r.get("degree") or "").strip():
                gaps.append({
                    "key": f"education_degree@{r['id']}",
                    "type": "text",
                    "row_table": "educations",
                    "row_id": r["id"],
                    "row_col": "degree",
                    "anchor": anchor,
                    "compulsory": True
                })

            if not (r.get("institution") or "").strip():
                gaps.append({
                    "key": f"education_institution@{r['id']}",
                    "type": "text",
                    "row_table": "educations",
                    "row_id": r["id"],
                    "row_col": "institution",
                    "anchor": anchor,
                    "compulsory": True
                })

            if not (r.get("end_date_original") or "").strip():
                gaps.append({
                    "key": f"education_grad_year@{r['id']}",
                    "type": "number",
                    "row_table": "educations",
                    "row_id": r["id"],
                    "row_col": "end_date_original",
                    "anchor": anchor,
                    "compulsory": True
                })

    # Skills gaps
    if not _has_any_skills(db, user_id):
        gaps.append({
            "key": "skills",
            "text": "Skills (comma-separated)",
            "type": "text",
            "compulsory": True
        })

    # Experience gaps
    exp_rows = _exp_rows(db, user_id)
    is_fresher = _is_fresher(db, user_id)

    if not exp_rows and not is_fresher:
        base_exp_gaps = [
            {"key": "experience_company", "text": "Most recent company", "type": "text", "compulsory": True},
            {"key": "experience_role", "text": "Your role there", "type": "text", "compulsory": True},
            {"key": "experience_start_end", "text": "Start and end dates", "type": "text", "compulsory": True},
        ]
        gaps.extend(base_exp_gaps)
    elif exp_rows and not is_fresher:
        for r in exp_rows:
            anchor = _anchor_exp(r)
            if not (r.get("start_date_original") or "").strip() or not (r.get("end_date_original") or "").strip():
                gaps.append({
                    "key": f"experience_start_end@{r['id']}",
                    "type": "text",
                    "row_table": "experiences",
                    "row_id": r["id"],
                    "row_col": "start_end",
                    "anchor": anchor,
                    "compulsory": True
                })

    # Project gaps for freshers
    if is_fresher and not _proj_rows(db, user_id):
        base_proj_gaps = [
            {"key": "project_title", "text": "Recent project title", "type": "text", "compulsory": True},
            {"key": "project_description", "text": "Short project description", "type": "text", "compulsory": True},
        ]
        gaps.extend(base_proj_gaps)

    # Language gaps
    langs = _lang_rows(db, user_id)
    if not langs:
        gaps.append({
            "key": "languages",
            "text": "Languages you speak (comma-separated)",
            "type": "text",
            "compulsory": True
        })
# Ask for missing proficiency for only those languages lacking it
    pending = _pending_language_proficiency(db, user_id)
    for lr in pending:
        gaps.append({
        "key": f"language_proficiency@{lr['id']}",
        "text": "Language proficiency",
        "type": "enum",
        "enum": ["Native", "Fluent", "Advanced", "Intermediate", "Basic"],
        "row_table": "languages",
        "row_id": lr["id"],
        "row_col": "proficiency_level",
        "anchor": (lr.get("language") or "").strip(),
        "compulsory": True
        })
    # else:
    #     for lr in langs:
    #         if not (lr.get("proficiency_level") or "").strip():
    #             gaps.append({
    #                 "key": f"language_proficiency@{lr['id']}",
    #                 "text": "Language proficiency",
    #                 "type": "enum",
    #                 "enum": ["Native", "Fluent", "Advanced", "Intermediate", "Basic"],
    #                 "row_table": "languages",
    #                 "row_id": lr["id"],
    #                 "row_col": "proficiency_level",
    #                 "anchor": (lr.get("language") or "").strip(),# or f"language #{lr['id']}",
    #                 "compulsory": True
    #             })

    return gaps


def _label_for_gap(g: Dict[str, Any]) -> str:
    key = g["key"].split("@")[0]
    anchor = g.get("anchor")
    field_names = {
        "education_location": "Education location",
        "education_start": "Education start date",
        "education_grad_year": "Education graduation year",
        "education_degree": "Education degree",
        "education_institution": "Education institution",
        "experience_location": "Experience location",
        "experience_start_end": "Experience Dates",
        "experience_company": "Experience company",
        "experience_role": "Experience role",
        "project_title": "Project title",
        "project_description": "Project description",
        "project_technologies": "Project technologies",
        "skills": "Skills",
        "languages": "Languages you speak",
        "language_proficiency": "Language proficiency",
        "profile_location": "Location",
        "profile_overall_experience": "Overall experience",
    }
    base = field_names.get(key, g.get("text") or key.replace("_", " ").title())
    return f"{base}: {anchor}" if anchor else base

def profile_gap_summary(db, user_id: str, max_items: int = 6) -> str:
    gaps = discover_profile_gaps(db, user_id)
    if not gaps:
        return "Great—your profile basics are complete; we'll move on to a few quick fit questions next."
    labels: List[str] = []
    for g in gaps:
        labels.append(_label_for_gap(g))
        if len(labels) >= max_items:
            break
    more = "" if len(gaps) <= max_items else " and more"
    return f"Quick heads-up: looks like we're missing {', '.join(labels)}{more}; could you confirm these so your profile matches jobs more accurately?"

def _datatype_hint(q: Dict[str, Any]) -> str:
    k, t = q["key"], q["type"]
    if t == "enum":
        return "choose one"
    if k.startswith("experience_start_end"):
        return "YYYY-MM to YYYY-MM"
    if k.startswith(("education_start",)):
        return "YYYY-MM-DD"
    if any(k.startswith(x) for x in ("project_technologies","skills","preferred_locations","languages")):
        return "comma-separated"
    if k.startswith("experience_bullets"):
        return "one per line or ';'"
    if t == "number":
        return "number"
    if t == "range":
        return "min-max monthly"
    return "short text"

def _sanitize_one_sentence(qtext: str, base_without_hint: str, hint: str) -> str:
    s = (qtext or "").strip().replace("\n", " ")
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(rf"\s*\(\s*{re.escape(hint)}\s*\)\s*([.?!])\s*$", r"\1", s)
    s = re.sub(rf"\s*\(\s*{re.escape(hint)}\s*\)\s*$", "", s)
    s = s.replace("[", "").replace("]", "")
    if "?" in base_without_hint and not s.endswith("?"):
        s = s.rstrip(".! ") + "?"
    return f"{s} ({hint})"

async def ask_question_text(db, user_id: str, question: Dict[str, Any]) -> str:
    base_key = question["key"].split("@")[0]
    hint = _datatype_hint(question)
    anchor = question.get("anchor")

    #  FIX: Dynamic text for relocation question (Your Idea)
    if base_key == "relocation_ok":
        prefers_gcc_flag, _ = _prefers_gcc(db, user_id)
        if prefers_gcc_flag:
            base = "Are you open to roles across the Middle East?" # Your requested phrasing
        else:
            base = "Are you open to relocating for the right opportunity?"
    else:
        base = FRIENDLY_FALLBACKS.get(base_key, "Could you share this detail, please?")

    if anchor:
        key = question["key"]
        if key.startswith("experience_location"): txt = f"And for your {anchor} role, which city and country was that in? ({hint})"
        elif key.startswith("experience_start_end"):   txt = f"For your role at {anchor}, when did you start and end? ({hint})"
        elif key.startswith("education_location"): txt = f"Which city and country did you study at for {anchor}? ({hint})"
        elif key.startswith("education_start"):    txt = f"When did you begin your studies at {anchor}? ({hint})"
        elif key.startswith("education_degree"):   txt = f"For your studies at {anchor}, what was your degree? ({hint})"
        elif key.startswith("education_institution"): txt = f"And what was the name of the institution for your {anchor} degree? ({hint})"
        elif key.startswith("education_grad_year"):   txt = f"What year did you graduate from {anchor}? ({hint})"
        elif key.startswith("project_title"):      txt = f"For that project, what title should we use? ({hint})"
        elif key.startswith("project_description"):txt = f"Could you provide a one-line description for the {anchor} project? ({hint})"
        elif key.startswith("language_proficiency"):  txt = f"For {anchor}, what's your proficiency level? ({hint})"
        else:                                      txt = f"{base} ({hint})"
    else:
        txt = f"{base} ({hint})"

    if question.get("type") == "enum" and question.get("enum"):
        opts = ", ".join(question["enum"])
        txt = f"{txt} Options: {opts}"

    if question["type"] in {"enum", "number", "range"} or not QUESTION_TONE:
        return txt

    rephrased = await generate_text(
        "Rewrite into ONE friendly sentence for a candidate-first recruiter chatbot. "
        "Output ONLY the sentence, no extra lines. Keep the hint in parentheses unchanged. "
        "Do not add placeholders or brackets; keep the original meaning and ask as a question.",
        f"Question: {txt}",
        max_new_tokens=48, temperature=0.2
    )
    base_wo_hint = txt[: txt.rfind(f" ({hint})")] if f" ({hint})" in txt else txt
    return _sanitize_one_sentence(rephrased or txt, base_wo_hint, hint)

# Classification: treat per-language proficiency as a profile gap so it appears in the same phase
_PROFILE_GAP_PREFIXES = ("profile_", "education_", "experience_", "project_")
_PROFILE_GAP_KEYS = {"skills", "languages", "certification_name", "language_proficiency"}

def _is_profile_gap_key(base_key: str) -> bool:
    if base_key in _PROFILE_GAP_KEYS:
        return True
    return any(base_key.startswith(p) for p in _PROFILE_GAP_PREFIXES)

def _is_questionnaire_key(base_key: str) -> bool:
    return not _is_profile_gap_key(base_key)

_REFUSAL_TOKENS = {"skip","pass","prefer not","rather not","not comfortable","do not want","don't want","n/a","na","nope"}
_UNKNOWN_TOKENS = {"dont know","don't know","idk","unsure","not sure","no idea","unknown"}

def _is_refusal_or_unknown(s: str) -> bool:
    t = (s or "").strip().lower()
    return any(tok in t for tok in (_REFUSAL_TOKENS | _UNKNOWN_TOKENS))

def _visa_requires_expiry(status: str) -> bool:
    s = (status or "").strip().lower()
    return s in {"employment","visit","dependent","student"}

# =========================
# Core value/answered checks
# =========================

# FIX: Restored the missing function
def _question_answered_in_db(db, user_id: str, q: Dict[str, Any]) -> bool:
    """
    Returns True if all target_columns for this questionnaire item are non-empty in resumes.
    Only applied to questionnaire keys (not profile gaps).
    """
    tcols = q.get("target_columns") or []
    if not tcols:
        return False
    cols = ", ".join(tcols)
    row = db.execute(text(f"SELECT {cols} FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
    if not row:
        return False
    return all((str(v).strip() if v is not None else "") != "" for v in row)

# =========================
# Questionnaire ordering with conditional flow
# =========================
def reorder_questions_post_greet(base_questions: List[Dict[str, Any]], db, user_id: str) -> List[Dict[str, Any]]:
    # The profile_gaps list now correctly contains only the necessary fields.
    # After a fresher pivot, it will correctly contain the project gaps.
    profile_gaps = discover_profile_gaps(db, user_id)
    
    # Filter out questions that are already profile gaps or answered
    q_all = [q for q in base_questions if not _is_profile_gap_key(q["key"]) and not _question_answered_in_db(db, user_id, q)]
    by_key = {q["key"]: q for q in q_all}

    def add_if(keys: List[str], dst: List[Dict[str, Any]]):
        for k in keys:
            if k in by_key: dst.append(by_key[k])

    ordered = profile_gaps
    q_items = []
    
    # 1. Ask Nationality First
    add_if(["nationality"], q_items)

    # 2. Check Logic Flags
    prefers_gcc, _ = _prefers_gcc(db, user_id)
    is_national = _is_gcc_national(db, user_id)

    if prefers_gcc:
        # LOGIC:
        if is_national:
            # GCC Citizen -> Skip everything (Implied Yes)
            pass 
        else:
            # Expat (Inside or Outside GCC) -> Ask generic Work Auth
            add_if(["work_authorization_ok"], q_items)
            # REMOVED: current_visa_status logic
    else:
        # Non-GCC Target -> Ask Relocation
        add_if(["relocation_ok"], q_items)

    # 3. Notice Period
    add_if(["notice_period_days"], q_items)

    # 4. Combined Salary Logic
    has_salary = _question_answered_in_db(db, user_id, {"target_columns": ["current_monthly_salary"]})
    has_expect = _question_answered_in_db(db, user_id, {"target_columns": ["expected_salary_min"]})
    
    if not has_salary or not has_expect:
         q_items.append({
            "key": "salary_combined",
            "text": "Could you share your current and expected monthly salary?",
            "type": "complex"
         })

    # 5. Remaining Items
    add_if(["passport_available"], q_items)
    add_if(["language_proficiency"], q_items)
    
    final_q = []
    add_if(["day_to_day_tasks"], final_q)

    # Final Assembly
    final, seen_keys = [], set()
    for q in ordered + q_items + final_q:
        k = q.get("key")
        if not k or k in seen_keys: continue
        seen_keys.add(k)
        final.append(q)
    return final

# =========================
# User reply handler (RESTORED TO ORIGINAL ROBUST LOGIC)
# =========================
async def handle_user_reply(db, user_id: str, question: Dict[str, Any], user_text: str) -> Dict[str, Any]:
    base_key = question["key"].split("@")[0]
    is_compulsory = question.get("compulsory", False)
    question_prompt = await ask_question_text(db, user_id, question)

    _yt = (user_text or "").strip().lower()

    # FIX: Check for "yes" or "no" more loosely to catch "no i don't", "no thanks"
    is_strict_yes = _yt in {"yes", "yeah", "sure", "ok", "yep"}
    is_strict_no = _yt in {"no", "nope", "nah"} or _yt.startswith("no ") or _yt.startswith("no,")
    
    if not is_compulsory and (is_strict_yes or is_strict_no):
        if is_strict_yes: return {"ok": False, "clarify": question_prompt}
        if is_strict_no:
            write_answer_and_update(db, user_id, question, {"value": "Not provided"})
            # FIX: Add the NEXT_Q_TOKEN to ensure the bot moves to the next question.
            return {"ok": True, "ack": f"No problem, let's move on. {NEXT_Q_TOKEN}"}

    # --- Two-Stage Extraction Pipeline ---
    extracted = None
    if question["type"] in {"enum", "number", "range"}:
        extracted = extract_structured(question, user_text)

    llm_result = None
    if not extracted:
        llm_result = await llm_extract_with_status(question, user_text)
        if llm_result and llm_result.get("status") == "ok":
            extracted = {"value": llm_result.get("value")}

    # --- Process Results & Intents ---
    
    # FIX 1: Intelligent Fresher Flow using LLM pre-check
    if base_key == "experience_company" and extracted and extracted.get("value") == "NO_EXPERIENCE":
        rid_row = db.execute(text("SELECT id FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
        if rid_row:
            rid = rid_row[0]
            db.execute(text("DELETE FROM experiences WHERE resume_id=:rid"), {"rid": rid})
            db.execute(text("INSERT INTO experiences(resume_id, company, role) VALUES(:rid, 'N/A', 'No Professional Experience')"), {"rid": rid})
            db.commit()
        return {"ok": True, "ack": f"No problem, thanks for confirming. We'll focus on your projects instead. {NEXT_Q_TOKEN}"}

    if extracted and (extracted.get("value") is not None or 'min' in extracted):
        try:
            value_to_validate = extracted if 'min' in extracted else extracted.get("value")
            validated = validate_answer(question, value_to_validate)
            write_answer_and_update(db, user_id, question, validated)

            if _should_side_reply(user_text):
                return {"ok": True, "ack": await _generate_side_reply(base_key, user_text, question_prompt, "append_next")}

            ack_msg = f"Got it! {NEXT_Q_TOKEN}"
            if question["type"] == "range" and isinstance(validated, dict):
                ack_msg = f"Got it, {validated.get('min')}-{validated.get('max')} monthly. {NEXT_Q_TOKEN}"
            return {"ok": True, "ack": ack_msg}
            
        except ValueError as e:
            # FIX 3: Friendly Error Message for Enums
            msg = str(e)
            if "Value must be one of" in msg:
                opts = ", ".join(question.get("enum", []))
                return {"ok": False, "clarify": f"Please choose one of the following: {opts}"}
            return {"ok": False, "clarify": msg}

    # --- Handle non-answers and Fallbacks ---
    is_refusal = (llm_result and llm_result.get("status") == "no_answer")
    if is_refusal:
        if is_compulsory:
            return {"ok": False, "clarify": f"This is a key detail for your profile, so it's required. {question_prompt}"}
        else:
            return {"ok": False, "clarify": "I understand. This detail helps your profile stand out. Would you like to answer it now? (Yes/No)"}

    is_side_question = (llm_result and llm_result.get("status") == "chitchat") or _should_side_reply(user_text)
    if is_side_question:
        return {"ok": False, "clarify": await _generate_side_reply(base_key, user_text, question_prompt, "redirect")}
    
    # FIX 2: Final, Robust Fallback for text fields with URL Validation
    cleaned_text = user_text.strip()
    if cleaned_text:
        # --- NEW VALIDATION CHECK ---
        # Before saving raw text, check if it violates core format rules
        if base_key == "profile_email" and not EMAIL_RE.match(cleaned_text):
            return {"ok": False, "clarify": "That doesn't look like a valid email. Please check the format (e.g., name@example.com)."}
        
        if base_key == "profile_linkedin" and not LINKEDIN_RE.match(cleaned_text):
            return {"ok": False, "clarify": "Please provide a full LinkedIn URL (e.g., https://linkedin.com/in/yourname)."}
            
        if base_key == "profile_phone" and not PHONE_RE.match(cleaned_text):
             # Basic length check fallback if regex is too strict
            if len(cleaned_text) < 7:
                return {"ok": False, "clarify": "Please enter a valid phone number (at least 7 digits)."}

        # If it passes validation, save it.
        write_answer_and_update(db, user_id, question, {"value": cleaned_text})
        return {"ok": True, "ack": f"Got it! {NEXT_Q_TOKEN}"}

    return {"ok": False, "clarify": f"I'm not sure I understood. {question_prompt}"}
