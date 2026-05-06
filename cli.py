# cli.py

import sys
from sqlalchemy import text

from db import SessionLocal, init_questionnaire_tables
from app.generator import build_question_queue
from app.orchestrator import ask_question_text, handle_user_reply, greet_user, profile_gap_summary, NEXT_Q_TOKEN

def confirm_known(db, user_id: str):
    # Suppressed per request: do not show any preview of stored details
    return

def _nudge_for_empty():
    print("(Please enter a response or type 'help' if you need clarification.)")

def run_cli(user_id: str, questions_path: str = "questions.json"):
    init_questionnaire_tables()
    db = SessionLocal()

    # Track if we already inlined the next question inside the previous ack
    suppress_first_prompt_key = None

    try:
        print(greet_user(db, user_id))
        print(profile_gap_summary(db, user_id))
        confirm_known(db, user_id)
        print(f"\n\nQuestionnaire for user_id={user_id}\n")

        while True:
            queue = build_question_queue(db, user_id, questions_path)
            if not queue:
                print("All questions completed. Goodbye.")
                db.execute(text("""
                    INSERT INTO candidate_questionnaire(user_id, status, last_question_key, created_at, updated_at)
                    VALUES(:uid, 'completed', NULL, NOW(), NOW())
                    ON CONFLICT (user_id)
                    DO UPDATE SET status='completed', last_question_key=NULL, updated_at=NOW()
                """), {"uid": user_id})
                db.commit()
                break

            q = queue[0]
            print("--------------------------------------------------")

            asked = False
            while True:
                if not asked:
                    if suppress_first_prompt_key == q["key"]:
                        # We already printed this question inside the previous ack
                        suppress_first_prompt_key = None
                        asked = True
                    else:
                        print(ask_question_text(db, user_id, q))
                        asked = True

                try:
                    user_text = input("> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nSession ended; your progress is saved.")
                    return

                if user_text == "":
                    _nudge_for_empty()
                    continue

                result = handle_user_reply(db, user_id, q, user_text)

                if not result.get("ok"):
                    clarify_msg = result.get("clarify") or "Could you clarify?"
                    print(clarify_msg)
                    # Do NOT reprint the question; wait for input again
                    continue

                # ok=True
                ack = result.get("ack") or ""

                # If the ack contains a next-question placeholder, compute the next question now
                if NEXT_Q_TOKEN in ack:
                    next_queue = build_question_queue(db, user_id, questions_path)
                    if next_queue:
                        next_q = next_queue[0]
                        next_prompt = ask_question_text(db, user_id, next_q)
                        ack = ack.replace(NEXT_Q_TOKEN, next_prompt)
                        # Suppress printing this next prompt on the next loop, since we've inlined it now
                        suppress_first_prompt_key = next_q["key"]
                    else:
                        ack = ack.replace(NEXT_Q_TOKEN, "We’re set—no more questions right now.")

                if ack:
                    print(ack)

                # Optional cursor
                db.execute(text("""
                    INSERT INTO candidate_questionnaire(user_id, status, last_question_key, created_at, updated_at)
                    VALUES(:uid, 'in_progress', :qk, NOW(), NOW())
                    ON CONFLICT (user_id)
                    DO UPDATE SET status='in_progress', last_question_key=:qk, updated_at=NOW()
                """), {"uid": user_id, "qk": q["key"]})
                db.commit()
                break

    finally:
        db.close()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--user-id", type=str, default=None)
    parser.add_argument("--email", type=str, default=None)
    parser.add_argument("--questions", type=str, default="questions.json")
    args = parser.parse_args()

    if args.user_id is None and not args.email:
        print("Usage: python cli.py --user-id 1 --questions PATH or --email someone@example.com")
        sys.exit(1)

    if args.email and args.user_id is None:
        db = SessionLocal()
        try:
            row = db.execute(text("SELECT user_id FROM resumes WHERE email=:em"), {"em": args.email}).fetchone()
            if not row:
                print(f"No resume row for email: {args.email}")
                sys.exit(1)
            args.user_id = int(row[0])
            print(f"Resolved user_id={args.user_id}")
        finally:
            db.close()

    run_cli(args.user_id, args.questions)
