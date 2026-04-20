# Multi-Agent AI Auto Job Application

An intelligent job application automation platform using AI agents and RAG (Retrieval-Augmented Generation) to discover, score, tailor resumes, and auto-fill LinkedIn Easy Apply forms.

## Features

- **Scout Agent**: Discovers relevant jobs from LinkedIn using Groq LLM for scoring
- **Tailor Agent**: Customizes resumes per job using AI
- **Applicant Agent**: Auto-fills LinkedIn Easy Apply forms with stealth mode + RAG
- **RAG System**: Learns from user responses to improve form-filling accuracy
- **Real-time Streaming**: SSE-based live job discovery feed on dashboard
- **Advanced Filtering**: Sort, filter by score, date, company, location, experience, job type, industry
- **Multi-source**: LinkedIn, Naukri, Indeed support (currently LinkedIn Easy Apply focused)

## Tech Stack

### Backend
- Flask + SQLAlchemy
- PostgreSQL + pgvector for embeddings
- Celery + Redis async task queue
- Playwright for browser automation
- Groq LLM (llama-3.1-8b-instant) for scoring
- Sentence Transformers for RAG embeddings

### Frontend
- React + TypeScript
- Zustand for state management
- Tailwind CSS
- EventSource (SSE) for real-time updates

### Infrastructure
- Docker-ready
- Environment-based config
- JWT authentication
- AWS S3 for resume storage

## Quick Start

### Prerequisites
- Python 3.13+
- Node.js 18+
- PostgreSQL 12+
- Redis
- pgvector extension for PostgreSQL

### Backend Setup
```bash
cd backend
pip install -r requirements.txt
export PYTHONPATH=.
alembic upgrade head
python run.py
```

### Frontend Setup
```bash
cd frontend
npm install
npm run dev
```

### Docker Compose
From the repository root:
```bash
docker compose up --build
```

This starts:
- PostgreSQL
- Redis
- Flask API
- Celery worker

If you only want the worker and required services:
```bash
docker compose up --build worker
```

### Celery Worker (local Python)
```bash
cd backend
celery -A celery_app.celery worker --loglevel=info --pool=solo
```

## Environment Variables

### Backend (.env)
- `GROQ_API_KEY`: Groq API key for LLM
- `DATABASE_URL`: PostgreSQL connection
- `REDIS_URL`: Redis connection
- `FRONTEND_URL`: Frontend URL for CORS
- `AWS_*`: S3 credentials for resume storage
- `JWT_SECRET_KEY`: JWT signing key

### Frontend (.env)
- `VITE_API_URL`: Backend API URL

## Key Endpoints

- `POST /api/v1/agents/scout/start` - Start job scouting
- `GET /api/v1/agents/scout/stream` - Real-time job stream (SSE)
- `GET /api/v1/applications` - List applications with filters
- `POST /api/v1/applications/:id/approve` - Approve application
- `POST /api/v1/applications/:id/manual-answers` - Submit manual form answers (RAG training)

## Application Flow

1. **Scout**: Agent discovers jobs matching user profile
2. **Score**: Jobs scored against resume (0-100)
3. **Approve**: User reviews and approves jobs
4. **Tailor**: Resume tailored per job
5. **Apply**: Auto-fill LinkedIn Easy Apply form
   - Try RAG lookup for similar past answers
   - Fallback to rule-based fill (phone, Yes/No, N/A)
   - If unanswerable → MANUAL_REQUIRED status
6. **Learn**: User answers unanswered questions → saved as RAG embeddings
7. **Repeat**: Next similar form uses learned answers

## RAG System

- Stores Q&A pairs with 384-dim embeddings (all-MiniLM-L6-v2)
- pgvector enables cosine similarity search in PostgreSQL
- Similarity threshold: 0.75
- Manual answers marked with `source=MANUAL`
- Auto-filled answers marked with `source=AUTO`

## Status Flow

```
PENDING → APPROVED → IN_PROGRESS → APPLIED
                   ↘ MANUAL_REQUIRED (user answers questions)
         ↘ REJECTED
         ↘ FORM_REQUIRED (external redirect, not Easy Apply)
         ↘ FAILED
```

## Performance Notes

- Scout: Limited to 5 jobs/run to avoid rate limits
- Groq: 30 RPM free tier → 3s delay between scoring calls
- LinkedIn stealth mode: Disables `AutomationControlled` flag
- Playwright: Headless with stealth args to avoid detection

## Future Roadmap

- [ ] Naukri/Indeed Easy Apply support
- [ ] Email follow-up automation
- [ ] Interview scheduling integration
- [ ] Salary negotiation templates
- [ ] Team management/sharing

## License

MIT
