"""NDARA live voice line.

Anyone can call a phone number and take a short survey with an AI interviewer over Twilio
ConversationRelay. The model leads the talk; `ndara.engine.InterviewEngine` keeps the order of
the questions and checks every answer before it is written.

The design is in `docs/voice_design.md`. Start the server with `python -m ndara.voice`.

This package imports nothing by itself: only `agent.py`, `app.py` and `__main__.py` need
third-party packages (see `requirements-voice.txt`), and only when they are used.
"""
