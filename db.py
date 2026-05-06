import os
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

#DB_URL = os.getenv("DB_URL", "postgres-db://postgres:Teamupuser123@localhost:5432/resume_parser")
DB_URL = os.getenv("DB_URL")
if not DB_URL:
    raise RuntimeError("DB_URL is missing! Set it in .env or docker-compose")

print(f"[DB] Connecting to: {DB_URL.split('@')[-1] if '@' in DB_URL else 'hidden'}")
engine = create_engine(DB_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def init_questionnaire_tables():
    with engine.begin() as conn:
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS candidate_answers (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            question_key TEXT NOT NULL,
            answer_json JSONB NOT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
        )
        """))
        conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_answers_user_q
        ON candidate_answers(user_id, question_key)
        """))
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS candidate_questionnaire (
            id SERIAL PRIMARY KEY,
            user_id INTEGER UNIQUE NOT NULL,
            status TEXT NOT NULL,
            last_question_key TEXT,
            created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
            updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
        )
        """))
