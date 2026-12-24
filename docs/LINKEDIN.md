# LinkedIn demo video

[![Cover of the demo video](media/linkedin-cover.jpg)](media/linkedin-demo.mp4)

**[Open the video](media/linkedin-demo.mp4)**: 2 min 30 s, 1080 × 1350, MP4 (H.264), silent with text on screen.

| Time | Topic | Shown with |
|---|---|---|
| 0:00 | The problem | |
| 0:06 | High-level architecture | animation, same parts as the [README diagram](../README.md#high-level-architecture) |
| 0:17 | One claim through eight steps | live site, CLM004 |
| 0:25 | Ingestion | live site, CLM004 |
| 0:34 | Policies and calculation | live site, CLM004 |
| 0:43 | Citations and clause review | live site, CLM004 |
| 0:51 | Fraud signals | live site, CLM008 |
| 0:59 | Decision routing | animation |
| 1:09 | Skills and retrieval | live officer chatbot |
| 1:19 | Grounding | live officer chatbot |
| 1:29 | Prompt injection | earlier screenshot of the live site |
| 1:36 | Claimant chatbot | live site |
| 1:43 | Asynchronous processing | animation |
| 1:54 | Evaluation | results in the [README](../README.md#results) |
| 2:04 | Cost | live average of 15 claims, 24 December 2026 |
| 2:14 | Hosting and databases | |
| 2:24 | Links | |

Only the published sample claims appear. The screens are stills from the live site, joined and animated.

## Post text

> 40,000 health claims a month. 10 to 40 scanned pages each. A 4-day turnaround.
>
> That was the brief for the final round of the Healthcare FDE hackathon. This is what I built, on my own: a claims copilot that reads the scans, works out what the policy pays, and helps officers decide.
>
> My main design choice: humans set the rules, AI gathers the evidence and validates every clause, and officers make the judgement calls.
>
> 📄 Ingestion: Azure Document Intelligence reads every page, and each field links back to its place on the page
> 📘 Policies: a versioned rules engine calculates every rupee and names the clause
> 🔎 Citations and grounding: a number, name or quote must be in the source, or the answer is dropped and the copilot says "I don't know"
> 🧰 Skills and retrieval: exact lookup and stored records first, the model only for open questions
> 🔀 Routing: clean claims are decided automatically, any doubt goes to an officer
> ⚙️ Async: a PostgreSQL queue with leases and retries, no Kafka or Redis needed
>
> I paid for this myself, so cost was part of the design. There is one short model call per claim, common questions use no model, and the demo runs on free tiers. That comes to about ₹0.07 per claim for computing and model tokens, not counting OCR.
>
> Results: 20 of 20 labelled claims right to the rupee, 14 of 14 rejection cases, 23 of 23 damaged or tampered copies. These were measured with Tesseract OCR; Azure, used on the live site, is checked on two claims so far. I also used the 20 claims for tuning, so new hospitals still need their own test.
>
> Stack: Python, FastAPI, LangGraph, Neon PostgreSQL, Azure Document Intelligence, Groq, Vercel, GitHub Actions.
>
> Live demo (sample documents only): https://starr-claims-copilot-gray.vercel.app
> Code: https://github.com/KonaVenkataSaiLakshmi/starr-claims-copilot
>
> What would you want to see before trusting an AI system with a claim?
>
> #HealthcareAI #InsurTech #ForwardDeployedEngineer #GenAI #Hackathon
