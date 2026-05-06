def validate_answer(question, raw):
    t = question["type"]

    # === NEW: Allow complex objects (JSON) to pass through ===
    if t == "complex":
        return {"value": raw}

    if t == "enum":
        # FIX: Handle boolean values and other types properly
        if isinstance(raw, bool):
            val = str(raw).lower()
        else:
            val = (str(raw) if raw is not None else "").strip().lower()
        
        opts = [o.lower() for o in (question.get("enum") or [])]
        if not opts:
            return {"value": val}
        if val not in opts:
            raise ValueError(f"Value must be one of {opts}")
        return {"value": val}

    if t == "number":
        try:
            v = int(str(raw).strip())
        except Exception:
            raise ValueError("Please provide a whole number")
        mn = question.get("min")
        mx = question.get("max")
        if mn is not None and v < mn:
            raise ValueError(f"Number must be ≥ {mn}")
        if mx is not None and v > mx:
            raise ValueError(f"Number must be ≤ {mx}")
        return {"value": v}

    if t == "range":
        if not isinstance(raw, dict) or "min" not in raw or "max" not in raw:
            raise ValueError("Provide range as 'min-max' (e.g., 30000-60000)")
        try:
            mn = int(raw["min"]); mx = int(raw["max"])
        except Exception:
            raise ValueError("Provide range as 'min-max' (e.g., 30000-60000)")
        if mn > mx:
            raise ValueError("Range min cannot exceed max")
        qmn = question.get("min"); qmx = question.get("max")
        if qmn is not None and mn < qmn:
            raise ValueError(f"Min must be ≥ {qmn}")
        if qmx is not None and mx > qmx:
            raise ValueError(f"Max must be ≤ {qmx}")
        return {"min": mn, "max": mx}

    # FIX: Handle boolean values for other field types too
    if isinstance(raw, bool):
        val = str(raw).lower()
    else:
        val = (str(raw) if raw is not None else "").strip()
    
    if not val:
        raise ValueError("Please provide a non-empty response")
    return {"value": val}
