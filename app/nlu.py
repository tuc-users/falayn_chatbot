# services/nlu.py
# Deterministic extractors + schema-guided LLM JSON extractor with no-answer detection.

import re
import json
from typing import Optional, Dict, Any
from app.local_chat import generate_text

GCC_CURRENCIES = {
    "aed": "dirham", "sar": "riyal", "qar": "riyal",
    "kwd": "dinar", "omr": "rial", "bhd": "dinar",
}
CURRENCY = {"inr","usd","eur","aed","sar","qar","kwd","omr","bhd"}
YES = {"yes","y","yeah","yep","sure","ok","okay"}
NO  = {"no","n","nope","nah"}

RANGE_RE = re.compile(r"\b(\d[\d,\.]*)\s*[-–—]\s*(\d[\d,\.]*)\b")
NUM_RE   = re.compile(r"\b\d{1,6}\b")
LINKEDIN_RE = re.compile(r"(https?://)?(www\.)?linkedin\.com/in/[\w-]+/?")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b")
PHONE_RE = re.compile(r"(\+?\d{1,3}[-.\s]?)?(\(?\d{3}\)?[-.\s]?)?[\d\s.-]{7,}")

def _norm_num(tok: str) -> int:
    tok = tok.replace(",", "").lower().strip()
    if tok.endswith("k"):
        tok = tok[:-1] + "000"
    return int(float(tok))

def _strip_punct_lower(s: str) -> str:
    return re.sub(r"[^\w\s\-]", " ", s).lower().strip()

def extract_structured(question: Dict[str, Any], text: str):
    t = question["type"]
    s_raw = (text or "")
    s = _strip_punct_lower(s_raw)
    s = s.replace(" to ", "-").replace("–","-").replace("—","-")

    if t == "enum":
        tokens = s.split()
        if any(tok in YES for tok in tokens):
            return {"value": "yes"}
        if any(tok in NO for tok in tokens):
            return {"value": "no"}
        if "currency" in (question.get("key") or ""):
            for code, name in GCC_CURRENCIES.items():
                if code in tokens or name in s:
                    return {"value": code}
            if "rupee" in s or "indian" in s:
                return {"value": "inr"}
        allowed = [v.lower() for v in (question.get("enum") or [])]
        for tok in tokens:
            if tok in allowed:
                return {"value": tok}
        
        # FIX: If no keyword matched, return None so the LLM can interpret it.
        return None
    
    if t == "number":
        m = NUM_RE.search(s)
        if m:
            return {"value": int(m.group(0))}
        return None

    if t == "range":
        s_wo_cur = s
        for code in CURRENCY:
            s_wo_cur = s_wo_cur.replace(code, " ")
        for word in list(GCC_CURRENCIES.values()) + ["rupee","dollar","euro"]:
            s_wo_cur = s_wo_cur.replace(word, " ")
        m = RANGE_RE.search(s_wo_cur)
        if m:
            try:
                mn = _norm_num(m.group(1))
                mx = _norm_num(m.group(2))
                if mn <= mx:
                    return {"min": mn, "max": mx}
            except Exception:
                return None
        return None

    return {"value": s_raw.strip().strip(",")}

# ---------- Schema-guided LLM extraction with no-answer detection ----------
def _schema_hint_for(question: Dict[str, Any]) -> str:
    key = question["key"].split("@")[0]
    t = question["type"]
    
    # Allow the LLM to understand combined fields specifically
    if key == "salary_combined":
        return (
            "JSON object with keys: "
            "'current' (int or -1 if refused), "
            "'expected_min' (int), "
            "'expected_max' (int), "
            "'currency' (iso code like 'AED', 'USD'). "
            "Examples: "
            "'15k current 20k expected' -> {'current': 15000, 'expected_min': 20000, 'expected_max': 20000, 'currency': null}. "
            "'Expect 15k-20k' -> {'current': -1, 'expected_min': 15000, 'expected_max': 20000, 'currency': null}."
        )

    # Standard mappings
    mapping = {
        "profile_location": "City, Country string",
        "profile_overall_experience": "years as float (e.g. 1.5)",
        "profile_email": "valid email string",
        "profile_phone": "phone string",
        "profile_linkedin": "url string",
        "education_degree": "degree string",
        "education_institution": "university string",
        "education_grad_year": "year integer (YYYY)",
        "experience_company": "company name string",
        "experience_role": "job title string",
        "project_title": "title string",
        "skills": "comma-separated string",
        "nationality": "nationality string"
    }
    return mapping.get(key, f"extract as {t}")

def _parse_json(s: str) -> Optional[dict]:
    if not s: return None
    m = re.search(r"\{.*\}", s, flags=re.S) # Find the JSON object
    if not m: return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None

async def llm_extract_with_status(question: Dict[str, Any], user_text: str) -> Optional[dict]:
    hint = _schema_hint_for(question)
    # 1. Stronger System Prompt: Forces JSON strictly
    sys = (
        "You are a data extraction API. "
        "Output ONLY valid JSON. No Markdown. No explanations. "
        "Format: {\"status\": \"ok|no_answer|chitchat\", \"value\": <extracted_data>}"
        "Never invent information. Never add countries or regions not explicitly stated."
    )
    
    # 2. COMBINED RULES: Includes your Fresher logic AND the Location fix AND the Salary logic.
    usr = (
        f"Task: Extract '{question['key']}' based on Schema: {hint}\n"
        f"User Input: \"{user_text}\"\n\n"
        f"Strict Rules:\n"
        f"1. **LOCATION RULE**: Extract EXACTLY what the user wrote. Do NOT add a country if the user did not say it. (e.g., User: 'Salem' -> Value: 'Salem'. User: 'London' -> Value: 'London').\n"
        f"2. **FRESHER RULE**: If the QuestionKey is 'experience_company' and the user says they have no experience (e.g. 'I am a fresher'), set status='ok' and value='NO_EXPERIENCE'.\n"
        f"3. **NUMBERS**: Convert 'k' to 000 (e.g. 15k -> 15000).\n"
        f"4. **REFUSAL**: If user refuses or doesn't know, status='no_answer', value=null.\n"
        f"5. **CHITCHAT**: If input is off-topic, status='chitchat', value=null.\n"
        f"Output JSON:"
    )
    raw = await generate_text(sys, usr, max_new_tokens=96, temperature=0.0)
    parsed_json = _parse_json(raw)

    # Post-validation (same as before)
    if parsed_json and parsed_json.get("status") == "ok":
        key = question.get("key")
        value = parsed_json.get("value")
        if isinstance(value, str):
            if key == "profile_email" and not EMAIL_RE.match(value): parsed_json["status"] = "no_answer"
            elif key == "profile_linkedin" and not LINKEDIN_RE.match(value): parsed_json["status"] = "no_answer"
            elif key == "profile_phone" and not PHONE_RE.match(value): parsed_json["status"] = "no_answer"

    return parsed_json
