# services/generator.py

import json
from typing import List, Dict, Any
from app.orchestrator import reorder_questions_post_greet

def load_questions(path: str = "questions.json") -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def build_question_queue(db, user_id: str, questions_path: str = "questions.json") -> List[Dict[str, Any]]:
    """
    Build final queue AFTER greeting:
    1) Profile gaps (resume core, education, skills, experience, project, certification, languages)
    2) Questionnaire fields that are missing in DB
    3) Remaining questionnaire fields
    """
    base_questions = load_questions(questions_path)
    return reorder_questions_post_greet(base_questions, db, user_id)
