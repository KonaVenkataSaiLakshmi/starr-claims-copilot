# Assistant skills

One `.py` file = one capability. The assistant loads every file in this folder at start-up (override with `SKILLS_DIR`).
See `length_of_stay.py` for a complete 15-line example and `app/skills.py` for the rules a skill must follow
(read only through `sc`, never compute money, return sources). `GET /api/assistant/skills` lists what is installed and the
assistant's `help` answer is generated from the same registry, so a new skill documents itself.
