# services/updater.py
#
# Updates/resolutions:
# - Persist "yes"/"no" strings (not booleans) for work_authorization_ok, relocation_ok, passport_available
#   to avoid varchar(3) truncation when DB columns are text of length 3. 
# - Preserve existing idempotent upserts for skills/languages and anchored row updates for edu/exp/projects. 
# - NEW: Parse combined start-end date string for experiences.

import re
from sqlalchemy import text

def _clean_text_fragment(text: str) -> str:
    if not text:
        return text

    text = text.strip()

    prefixes = [
        "my project was",
        "the project was",
        "project was",
        "i built",
        "i developed",
        "i created"
    ]

    lower = text.lower()
    for p in prefixes:
        if lower.startswith(p):
            text = text[len(p):].strip()
            break

    return text.capitalize()

# Near the top (after imports)
NOT_PROVIDED = "Not provided"
COLUMN_MAP = {
    "grad_year": "end_date_original",   # education_grad_year
    "start": "start_date_original",     # education_start
    "end": "end_date_original",         # education_end
    "start_end": "start_date_original", # some older logic fallback
}


# ---------- Basic helpers ----------

def _get_resume_id(db, user_id: str) -> int | None:
    row = db.execute(text("SELECT id FROM resumes WHERE user_id=:uid"), {"uid": user_id}).fetchone()
    return int(row[0]) if row else None

def _ensure_resume(db, user_id: str) -> int:
    rid = _get_resume_id(db, user_id)
    if rid:
        return rid
    row = db.execute(text("INSERT INTO resumes(user_id) VALUES(:uid) RETURNING id"), {"uid": user_id}).fetchone()
    return int(row[0])

def _first_id(db, sql: str, args: dict) -> int | None:
    row = db.execute(text(sql), args).fetchone()
    return int(row[0]) if row else None

def _update_row_col(db, table: str, row_id: int, col: str, val):
    # Fix incorrect automatically generated column names
    col = COLUMN_MAP.get(col, col)

    db.execute(
        text(f"UPDATE {table} SET {col}=:v WHERE id=:id"),
        {"v": val, "id": row_id}
    )

def _norm_date(s: str) -> str | None:
    s = (s or "").strip()
    if not s or s.lower() in {"present", "current", "now", "ongoing", "till date"}:
        return None
    return s if re.match(r"^\d{4}-\d{2}-\d{2}$", s) else None

def _set_exp_dates_if_col(db, row_id: int, col: str, raw: str | None):
    if col == "start_date_original":
        _update_row_col(db, "experiences", row_id, "start_date_original", raw)
        _update_row_col(db, "experiences", row_id, "start_date_normalized", _norm_date(str(raw) if raw is not None else None))
    elif col == "end_date_original":
        _update_row_col(db, "experiences", row_id, "end_date_original", raw)
        _update_row_col(db, "experiences", row_id, "end_date_normalized", _norm_date(str(raw) if raw is not None else None))

# NEW: Parse combined start-end date string
def _set_exp_start_end(db, row_id: int, raw: str | None):
    raw_str = (raw or "").strip()
    start_str, end_str = None, None
    
    # Regex to find two dates separated by a hyphen
    m = re.search(r"(.+?)\s*[-–—]\s*(.+)", raw_str)
    if m:
        start_str = m.group(1).strip()
        end_str = m.group(2).strip()
    else: # Fallback for single date or unparseable string
        start_str = raw_str

    _update_row_col(db, "experiences", row_id, "start_date_original", start_str)
    _update_row_col(db, "experiences", row_id, "start_date_normalized", _norm_date(start_str))
    _update_row_col(db, "experiences", row_id, "end_date_original", end_str)
    _update_row_col(db, "experiences", row_id, "end_date_normalized", _norm_date(end_str))

def _set_edu_dates_if_col(db, row_id: int, col: str, raw):
    raw_str = str(raw) if raw is not None else None

    if col == "start_date_original":
        db.execute(
            text("UPDATE educations SET start_date_original=:v, start_date_normalized=:n WHERE id=:id"),
            {"v": raw, "n": _norm_date(raw_str), "id": row_id},
        )
    elif col == "end_date_original":
        db.execute(
            text("UPDATE educations SET end_date_original=:v, end_date_normalized=:n WHERE id=:id"),
            {"v": raw, "n": _norm_date(raw_str), "id": row_id},
        )



# ---------- Skills ----------

def _ensure_skill_id(db, name: str) -> int:
    row = db.execute(text("SELECT id FROM skill_definitions WHERE LOWER(name)=LOWER(:n)"), {"n": name}).fetchone()
    if row:
        return int(row[0])
    row = db.execute(text("INSERT INTO skill_definitions(name) VALUES(:n) RETURNING id"), {"n": name}).fetchone()
    return int(row[0])

def _link_skill(db, resume_id: int, skill_id: int):
    db.execute(
        text("""
            INSERT INTO candidate_skills(resume_id, skill_id)
            VALUES(:rid, :sid)
            ON CONFLICT DO NOTHING
        """),
        {"rid": resume_id, "sid": skill_id},
    )


# ---------- Languages ----------

LEVEL_MAP = {
    "native": {"native", "mother tongue", "mothertongue", "first language", "bilingual"},
    "fluent": {"fluent", "c2", "c1", "full professional", "full-professional", "professional working", "professional"},
    "advanced": {"advanced", "upper-intermediate", "upper intermediate"},
    "intermediate": {"intermediate", "b1", "b2", "working proficiency", "conversational"},
    "basic": {"basic", "elementary", "a1", "a2", "beginner", "limited working", "limited"},
}
LEVEL_LOOKUP = {syn: key for key, syns in LEVEL_MAP.items() for syn in syns}

def _canon_level(s: str | None) -> str | None:
    if not s:
        return None
    t = re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()
    v = LEVEL_LOOKUP.get(t)
    return v.title() if v else s.strip().title()

def _parse_language_list(raw: str) -> list[str]:
    s = (raw or "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\b(the|my|i|im|i'm|i am|are|is|which|that|think|with|in|languages?|speak|know)\b", " ", s, flags=re.I)
    parts = re.split(r"[,;]+", s)
    langs = []
    for p in parts:
        t = re.sub(r"[^A-Za-z \-]", "", p).strip()
        if not t:
            continue
        langs.append(t.title())
    seen = set(); out = []
    for l in langs:
        k = l.lower()
        if k in seen: 
            continue
        seen.add(k); out.append(l)
    return out

def _parse_lang_level_pairs(raw: str) -> list[tuple[str, str]]:
    s = (raw or "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s{2,}", " ", s).strip()
    items = re.split(r"[;,]+", s)
    out = []
    for it in items:
        t = it.strip()
        if not t:
            continue
        m = (
            re.match(r"^(?P<lang>[A-Za-z \-]+)[:\-]\s*(?P<lvl>[A-Za-z \-]+)$", t)
            or re.match(r"^(?P<lang>[A-Za-z \-]+)\((?P<lvl>[A-Za-z \-]+)\)$", t)
        )
        if not m:
            continue
        lang = re.sub(r"[^A-Za-z \-]", "", m.group("lang")).strip().title()
        lvl = _canon_level(m.group("lvl"))
        if lang and lvl:
            out.append((lang, lvl))
    dedup = {}
    for lang, lvl in out:
        dedup[lang.lower()] = (lang, lvl)
    return list(dedup.values())

def _upsert_language_row(db, resume_id: int, language: str, level: str | None = None):
    row = db.execute(
        text("""
            SELECT id FROM languages
            WHERE resume_id=:rid AND LOWER(language)=LOWER(:lang)
            LIMIT 1
        """),
        {"rid": resume_id, "lang": language},
    ).fetchone()
    if row:
        if level:
            db.execute(
                text("UPDATE languages SET proficiency_level=:lvl WHERE id=:id"),
                {"lvl": level, "id": int(row[0])},
            )
        return
    db.execute(
        text("INSERT INTO languages(resume_id, language, proficiency_level) VALUES(:rid, :lang, :lvl)"),
        {"rid": resume_id, "lang": language, "lvl": level or None},
    )


# ---------- Latest row helpers ----------

def _latest_education_id(db, resume_id: int) -> int | None:
    return _first_id(
        db,
        "SELECT id FROM educations WHERE resume_id=:rid "
        "ORDER BY COALESCE(end_date_normalized, DATE '1900-01-01') DESC, id DESC LIMIT 1",
        {"rid": resume_id},
    )

def _latest_experience_id(db, resume_id: int) -> int | None:
    return _first_id(
        db,
        "SELECT id FROM experiences WHERE resume_id=:rid "
        "ORDER BY COALESCE(end_date_normalized, NOW()) DESC, id DESC LIMIT 1",
        {"rid": resume_id},
    )

def _latest_project_id(db, resume_id: int) -> int | None:
    return _first_id(
        db,
        "SELECT id FROM projects WHERE resume_id=:rid ORDER BY id DESC LIMIT 1",
        {"rid": resume_id},
    )


# ---------- Value cleanup before write ----------

def _cleanup_location(val: str) -> str | None:
    s = (val or "").strip()
    if s in {".", ",", "-", "_"}:
        return None

    s = re.sub(r"\s+which\s+is\s+in\s+", ", ", s, flags=re.I)
    s = re.sub(r"\b([A-Za-z][A-Za-z \-]+)\s+in\s+([A-Za-z][A-Za-z \-]+)\b", r"\1, \2", s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s).strip(" ,.")
    s = s.replace("TamilNadu", "Tamil Nadu")

    # ✅ FIX: safer regex
    s = re.sub(r"[^\w\s,\-]", "", s).strip(" ,")

    return s or None


def _cleanup_salary_as_int(val: str) -> int | None:
    s = str(val) if val is not None else ""
    # Find the first sequence of digits
    m = re.search(r"\d[\d,]*", s)
    if not m:
        return None
    try:
        # Remove commas and convert to integer
        return int(m.group(0).replace(",", ""))
    except (ValueError, IndexError):
        return None

# ================================
# 🔥 FIX 1: overall_experience
# ================================
def _cleanup_overall_experience(val: str) -> str | None:
    s = (str(val) if val is not None else "").strip().lower()
    
    # ✅ FIX: handle fresher properly
    if s in {"0", "0.0"}:
        return "0 years"

    if not s:
        return None

    month_tokens = {"m", "mo", "mos", "mth", "mths", "mnth", "mnths", "month", "months", "moth", "moths"}

    m = re.search(r"(\d+(\.\d+)?)\s*(y|yr|yrs|year|years)\b", s)
    if m:
        years = float(m.group(1))
        return f"{years:g} years"

    m2 = re.search(r"(\d+(\.\d+)?)\s*([a-z]+)\b", s)
    if m2 and m2.group(3) in month_tokens:
        months = float(m2.group(1))
        years = round(months / 12.0, 2)
        return f"{years:g} years"

    m3 = re.search(r"([\d\.]+)", s)
    if m3:
        num = float(m3.group(1))
        if num <= 24 and any(tok in s for tok in month_tokens):
            return f"{round(num / 12.0, 2):g} years"
        return f"{num:g} years"

    return None

def _yesno_str(val) -> str:
    s = str(val).strip().lower()
    if s in {"yes", "true", "1"}:
        return "yes"
    if s in {"no", "false", "0"}:
        return "no"
    # Fallback: treat anything else truthy as "yes"
    return "yes" if s else "no"

# === NEW VALIDATION FUNCTIONS ===
def _cleanup_phone(val: str) -> str | None:
    s = (val or "").strip()
    if not s:
        return None

    # Convert 00 → +
    if s.startswith("00"):
        s = "+" + s[2:]

    # ✅ FIX: handle messy +91 numbers
    if s.startswith("+91") and len(s) > 13:
        s = "+91" + s[-10:]

    cleaned = ""
    for i, char in enumerate(s):
        if i == 0 and char == "+":
            cleaned += char
        elif char.isdigit():
            cleaned += char

    if len(cleaned) < 7 or len(cleaned) > 16:
        return None

    return cleaned

def _cleanup_email(val: str) -> str | None:
    s = (val or "").strip()
    if not s: return None
    return s.lower()

def _cleanup_name(val: str) -> str | None:
    s = (val or "").strip()
    if not s: return None
    # "john doe" -> "John Doe"
    return s.title()

def _cleanup_linkedin_url(val: str) -> str | None:
    s = (val or "").strip()
    if not s: return None
    s = s.rstrip("/")
    if s.startswith("https://") or s.startswith("http://"):
        return s
    if "linkedin.com/in/" in s:
        return f"https://{s}"
    return s

def write_answer_and_update(db, user_id: str, question: dict, parsed):
    """
    Persist the validated value(s) from orchestrator into the right table/column(s).
    """
    rid = _ensure_resume(db, user_id)
    key = question["key"]
    base_key = key.split("@")[0]
    row_table = question.get("row_table")
    row_id = question.get("row_id")
    row_col = question.get("row_col")
    val = parsed.get("value") if isinstance(parsed, dict) else parsed
    is_placeholder = val == NOT_PROVIDED

    # === NEW: HANDLE COMBINED SALARY (Simplified & Intelligent) ===
    if base_key == "salary_combined":
        # Case A: Happy Path (LLM gave us a Dictionary)
        if isinstance(val, dict):
            # 1. Update Current Salary
            curr = val.get("current")
            if curr == -1:
                db.execute(text("UPDATE resumes SET current_monthly_salary=-1 WHERE id=:id"), {"id": rid})
            elif curr is not None:
                # The LLM has already cleaned this to an int, but we double-check
                db.execute(text("UPDATE resumes SET current_monthly_salary=:v WHERE id=:id"), {"v": int(curr), "id": rid})

            # 2. Update Expected Salary
            exp_min = val.get("expected_min")
            exp_max = val.get("expected_max")
            if exp_min is not None:
                mn = int(exp_min)
                mx = int(exp_max) if exp_max is not None else mn
                if mn > mx: mn, mx = mx, mn
                db.execute(text("UPDATE resumes SET expected_salary_min=:mn, expected_salary_max=:mx WHERE id=:id"), 
                           {"mn": mn, "mx": mx, "id": rid})

            # 3. Update Currency
            cur_code = val.get("currency")
            if cur_code:
                clean_cur = re.sub(r"[^A-Z]", "", str(cur_code).upper())[:5]
                db.execute(text("UPDATE resumes SET expected_salary_currency=:c WHERE id=:id"), {"c": clean_cur, "id": rid})
            return

        # Case B: Emergency Fallback (LLM failed to make JSON, returned string)
        # We assume if there's text, the user *tried* to answer. 
        # We extract the first number as Expected Salary to move the flow forward.
        else:
            txt = str(val).lower()
            txt = txt.replace(",", "")

            # ✅ FIX: handle decimals like 1.5k
            txt = re.sub(r'(\d+(\.\d+)?)k', lambda m: str(int(float(m.group(1)) * 1000)), txt)

            nums = re.findall(r'\d+', txt)
            if nums:
                fallback_val = int(nums[0])
                # Save as Expected
                db.execute(text("UPDATE resumes SET expected_salary_min=:mn, expected_salary_max=:mx WHERE id=:id"), 
                           {"mn": fallback_val, "mx": fallback_val, "id": rid})
                # Mark Current as skipped to break the loop
                db.execute(text("UPDATE resumes SET current_monthly_salary=-1 WHERE id=:id"), {"id": rid})
        return

    
    # === RESUME-LEVEL FIELDS (Standard Logic) ===
    resume_field_map = {
        "profile_name": "name", "profile_email": "email", "profile_phone": "phone",
        "profile_location": "location", "profile_linkedin": "linkedin",
        "profile_overall_experience": "overall_experience",
        "expected_salary_currency": "expected_salary_currency",
        "passport_available": "passport_available",
        "current_monthly_salary": "current_monthly_salary", "day_to_day_tasks": "day_to_day_tasks",
        "nationality": "nationality"
    }

    if base_key in resume_field_map:
        col = resume_field_map[base_key]

        # Special override: education fields — always write raw/cleaned string
        if base_key in {"education_degree", "education_institution"}:
            write_val = (val or "").strip() or None
        elif base_key == "education_grad_year":
            try:
                write_val = int(str(val).strip()) if val else None
            except (ValueError, TypeError):
                write_val = None
        else:
            # All other resume fields — Apply specific cleanup
            write_val = NOT_PROVIDED if is_placeholder else val
            
            if col == "location":
                write_val = _cleanup_location(val)
            elif col == "overall_experience":
                write_val = _cleanup_overall_experience(val)
            elif col == "linkedin":
                write_val = _cleanup_linkedin_url(val)
            elif col == "phone":
                write_val = _cleanup_phone(val)
            elif col == "email":
                write_val = _cleanup_email(val)
            elif col == "name":
                write_val = _cleanup_name(val)
            elif col == "current_monthly_salary":
                # Handle refusal (-1) vs actual value
                if is_placeholder:
                    write_val = -1
                else:
                    clean_int = _cleanup_salary_as_int(val)
                    write_val = clean_int if clean_int is not None else val
            
            # Special Boolean Handling
            if base_key == "passport_available":
                yn = _yesno_str(val)
                db.execute(
                    text("UPDATE resumes SET passport_available=:v WHERE id=:id"),
                    {"v": (True if yn == "yes" else False), "id": rid}
                )
                return

            if base_key == "expected_salary_currency" and isinstance(write_val, str):
                write_val = re.sub(r"[^A-Z]", "", write_val.upper())[:5] or write_val

        # Execute Update
        db.execute(
            text(f"UPDATE resumes SET {col}=:v WHERE id=:id"),
            {"v": write_val, "id": rid}
        )
        return

    # === Rest of your existing logic ===
    if base_key == "expected_salary_range_monthly":
        if is_placeholder:
            db.execute(text("UPDATE resumes SET expected_salary_min=0, expected_salary_max=0 WHERE id=:id"), {"id": rid})
            return
        mn = parsed.get("min")
        mx = parsed.get("max")
        if mn is not None and mx is not None and int(mn) > int(mx):
            mn, mx = mx, mn
        db.execute(text("UPDATE resumes SET expected_salary_min=:mi, expected_salary_max=:ma WHERE id=:id"),
                   {"mi": mn, "ma": mx, "id": rid})
        return

    if base_key == "notice_period_days":
        db.execute(text("UPDATE resumes SET notice_period_days=:v WHERE id=:id"),
                   {"v": (None if is_placeholder else int(val)), "id": rid})
        return

    if base_key == "experience_start_end":
        target_id = row_id or _latest_experience_id(db, rid)
        if target_id:
            _set_exp_start_end(db, target_id, None if is_placeholder else val)
        return

    if base_key in {"preferred_locations", "work_authorization_ok", "relocation_ok"}:
        col_map = {
            "preferred_locations": "preferred_locations",
            "work_authorization_ok": "work_authorization_ok",
            "relocation_ok": "relocation_ok"
        }
        out = NOT_PROVIDED if is_placeholder else (_yesno_str(val) if base_key != "preferred_locations" else val)
        db.execute(text(f"UPDATE resumes SET {col_map[base_key]}=:v WHERE id=:id"), {"v": out, "id": rid})
        return

    if base_key == "skills":
        if is_placeholder:
            return
        for name in [t.strip() for t in (val or "").split(",") if t.strip()]:
            _link_skill(db, rid, _ensure_skill_id(db, name))
        return

    if base_key == "languages":
        if is_placeholder:
            return
        for lang in _parse_language_list(val or ""):
            _upsert_language_row(db, rid, lang, None)
        return

    if base_key == "language_proficiency":
        if is_placeholder:
            return
        if row_id and row_table == "languages":
            lvl = _canon_level(val)
            if lvl:
                _update_row_col(db, "languages", row_id, "proficiency_level", lvl)
            return
        for lang, lvl in _parse_lang_level_pairs(val or ""):
            _upsert_language_row(db, rid, lang, lvl)
        return

    if base_key in {"experience_company", "experience_role", "experience_location"}:
        # 🔥 SAFETY: Skip because fresher case is already handled in orchestrator
        # Prevents overwriting 'N/A' + 'No Professional Experience'
        if isinstance(val, str) and val.lower() in ["no experience", "fresher", "0", "0 years", "no_experience"]:
            return
        exp_id = row_id or _latest_experience_id(db, rid)
        if not exp_id:
            new_row = db.execute(
                text("INSERT INTO experiences(resume_id) VALUES(:rid) RETURNING id"),
                {"rid": rid}
            ).fetchone()
            exp_id = int(new_row[0])

        col_name = base_key.replace("experience_", "")
        _update_row_col(db, "experiences", exp_id, col_name, val)
        if col_name in {"start_date_original", "end_date_original"}:
            _set_exp_dates_if_col(db, exp_id, col_name, val)
        return

    if row_table and row_id and row_col:
        write_val = val
        if is_placeholder:
            write_val = None if row_col in {"start_date_original", "end_date_original"} else NOT_PROVIDED
        if row_col == "grad_year":
            row_col = "end_date_original"

        _update_row_col(db, row_table, row_id, row_col, write_val)
        if row_table == "experiences":
            _set_exp_dates_if_col(db, row_id, row_col, write_val)
        elif row_table == "educations":
            _set_edu_dates_if_col(db, row_id, row_col, write_val)
        return

    if base_key.startswith("experience_"):
        latest = _latest_experience_id(db, rid)
        if latest:
            _update_row_col(db, "experiences", latest, base_key.replace("experience_", ""), val)

    elif base_key.startswith("education_"):
        edu_id = row_id or _latest_education_id(db, rid)
        if not edu_id:
            new_row = db.execute(
                text("INSERT INTO educations(resume_id) VALUES(:rid) RETURNING id"),
                {"rid": rid}
            ).fetchone()
            edu_id = int(new_row[0])
        col_name = base_key.replace("education_", "")
        if col_name == "grad_year": 
            col_name = "end_date_original"
        _update_row_col(db, "educations", edu_id, col_name, val)
        if col_name in {"start_date_original", "end_date_original"}:
             _set_edu_dates_if_col(db, edu_id, col_name, val)

    elif base_key.startswith("project_"):
        proj_id = row_id or _latest_project_id(db, rid)

        # 🔥 CLEAN PROJECT TITLE BEFORE INSERT/UPDATE
        if base_key == "project_title" and isinstance(val, str):
            val = _clean_text_fragment(val)

        # 🔥 Create row ONLY when title comes
        if not proj_id:
            if base_key == "project_title":
                new_row = db.execute(
                    text("INSERT INTO projects(resume_id, title) VALUES(:rid, :title) RETURNING id"),
                    {"rid": rid, "title": val}
                ).fetchone()
                proj_id = int(new_row[0])
            else:
                return  # 🚫 Wait until title is given

        # ✅ ALWAYS update after ensuring proj_id exists
        col_name = base_key.replace("project_", "")
        _update_row_col(db, "projects", proj_id, col_name, val)
