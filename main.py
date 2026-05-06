# app.py
from fastapi import FastAPI, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import socket
from contextlib import closing

from db import SessionLocal, init_questionnaire_tables
from app.orchestrator import greet_user, profile_gap_summary, ask_question_text, handle_user_reply, NEXT_Q_TOKEN
from app.generator import build_question_queue


app = FastAPI(title="Falayn Recruiting Chatbot")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/chatbot/static", StaticFiles(directory="static"),
          name="chatbot_static")


# Fix: Correct decorator
@app.on_event("startup")
async def startup_event():
    init_questionnaire_tables()
    print("Falayn Chatbot started! Visit → http://localhost:8001")


@app.get("/", response_class=HTMLResponse)
@app.get("/chatbot", response_class=HTMLResponse)
async def root():
    with open("index.html") as f:
        return f.read()


@app.get("/api/init")
@app.get("/chatbot/api/init")
async def api_init(user_id: str):
    if not user_id:
        raise HTTPException(400, "user_id required")
    db = SessionLocal()
    try:

        greet = greet_user(db, user_id)
        gap = profile_gap_summary(db, user_id) or ""
        queue = build_question_queue(db, user_id)
        if not queue:
            return {"done": True, "ack": "All questions completed."}
        prompt = await ask_question_text(db, user_id, queue[0])
        ack = f"{greet}\n\n{gap}\n\n{prompt}".strip()
        return {"done": False, "ack": ack}
    finally:
        db.close()


@app.post("/api/reply")
@app.post("/chatbot/api/reply")
async def api_reply(request: Request):
    data = await request.json()
    user_id = str(data.get("user_id", ""))
    text = (data.get("text") or "").strip()
    if not user_id or not text:
        raise HTTPException(400, "Invalid input")

    db = SessionLocal()
    try:
        queue = build_question_queue(db, user_id)
        if not queue:
            return {"ok": True, "done": True, "ack": "We're all done!"}

        result = await handle_user_reply(db, user_id, queue[0], text)

        if result.get("ok"):
            db.commit()

        if not result.get("ok"):
            return {"ok": False, "clarify": result.get("clarify", "Please clarify.")}

        ack = result.get("ack", "Got it!")
        next_queue = build_question_queue(db, user_id)

        if next_queue:
            next_prompt = await ask_question_text(db, user_id, next_queue[0])
            if NEXT_Q_TOKEN in ack:
                ack = ack.replace(NEXT_Q_TOKEN, next_prompt)
            else:
                ack = f"{ack}\n\n{next_prompt}"
            return {"ok": True, "done": False, "ack": ack.strip()}
        else:
            final_msg = ack.replace(NEXT_Q_TOKEN, "")
            return {"ok": True, "done": True, "ack": final_msg or "Thank you! Your profile is complete."}

    finally:
        db.close()


# Smart port finder
def find_free_port(start_port: int = 8001):
    ports_to_try = [start_port, 8002, 8003, 8004, 3002, 5002]
    for port in ports_to_try:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
            if s.connect_ex(('127.0.0.1', port)) != 0:
                print(f"Using free port: {port}")
                return port
    raise RuntimeError("No free ports found in range!")


if __name__ == "__main__":
    port = find_free_port(8001)
    print(f"Starting Falayn Chatbot on http://localhost:{port}")
    uvicorn.run("main:app", host="0.0.0.0", port=port,
                reload=True, log_level="info")
