# Deploying DocuMind to AWS

Two options. **Option 1 is what I recommend for a portfolio demo**: one server, $0 on an AWS Free plan account (paid from the sign-up credits), up in under an hour.
Option 2 is the production-shaped architecture; it's good to be able to explain it in interviews even if you
only run Option 1.

---

## Option 1: Single EC2 instance with Docker Compose (recommended for the demo)

```
Internet ──► Caddy :443 (HTTPS, free Let's Encrypt certificate for your DuckDNS domain)
              └─► ui:8501 ─► api:8000 ─► worker · postgres+pgvector · redis      (all on one EC2 t3.small)
```

On an AWS **Free plan** account (accounts created after 15 July 2025: $100 of credits, plus up to $100 more for
completing starter activities, for 6 months) this costs nothing: `t3.small` is Free Tier eligible, and the
instance, disk and public IP (about $20/month together) come out of the credits. Free plan accounts are never
charged; when the plan ends, upgrade the account or the instance stops.

1. **Launch the instance** (EC2 console → Launch instance)
   - Ubuntu Server 24.04 LTS, `t3.small` (2 GB RAM; the reranker and OCR need more than 1 GB), 25 GB gp3 disk
   - Key pair: create one (`.pem`) and keep it safe
   - Security group: SSH (22) from *My IP* only; HTTP (80) and HTTPS (443) from anywhere
2. **Give it a fixed address**: Elastic IPs → Allocate → Associate with the instance.
3. **Point a free domain at it**: at <https://www.duckdns.org>, create e.g. `documind-yourname` and set its IP
   to the Elastic IP.
4. **Install Docker** (and 2 GB of swap, so image builds never run out of memory)
   ```bash
   ssh -i documind-key.pem ubuntu@<elastic-ip>
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker ubuntu && exit   # log in again so the group applies
   ```
5. **Deploy**
   ```bash
   ssh -i documind-key.pem ubuntu@<elastic-ip>
   git clone https://github.com/<you>/documind.git && cd documind
   cp .env.example .env && nano .env   # LLM_API_KEY, JWT_SECRET, DEMO_ENABLED=true, DOMAIN=documind-yourname.duckdns.org
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
   docker compose -f docker-compose.yml -f docker-compose.prod.yml ps   # all running; api "healthy"
   ```
6. Open `https://documind-yourname.duckdns.org` and click **Try the demo**.
7. **Update after a push**: `git pull && docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build`
8. **Another app on the same server** (for example ActionPilot): Caddy also serves every site file in
   `caddy-sites/`, over a shared Docker network called `edge`. See [`caddy-sites/README.md`](../caddy-sites/README.md).
   Each app keeps its own containers and database; only Caddy is shared.

Only ports 80 and 443 (Caddy) and 22 (SSH, your IP only) are reachable from the internet. Postgres, Redis and the
API listen on the server itself (`127.0.0.1`), and the UI is only reachable through Caddy. Use a Gemini key
from a Google Cloud project without billing enabled: if the demo is abused, the free quota runs out and the
demo pauses until the next day, but you are never charged.

---

## Option 2: Managed services (production architecture)

```
               ┌──────────── ALB (HTTPS, ACM certificate) ────────────┐
Internet ──►   │  /        → ECS Fargate service: ui                   │
               │  /api/*   → ECS Fargate service: api (2+ tasks)       │
               └───────────────────────────────────────────────────────┘
                     api ──► ElastiCache Redis (RQ queue) ──► ECS service: worker (autoscale on queue depth)
                     api, worker ──► RDS PostgreSQL 17 (pgvector extension)
                     api, worker ──► S3 bucket (uploaded files), via the ECS task IAM role
                     secrets (LLM key, JWT secret, DB password) ──► AWS Secrets Manager → task env
```

| Piece | AWS service | Notes |
|---|---|---|
| Images | ECR | `documind-api` (also used by the worker) and `documind-ui` |
| API, worker, UI | ECS Fargate | Same image for API and worker; worker command `python -m app.worker` |
| Database | RDS PostgreSQL 17 | Run `CREATE EXTENSION vector;` (the app does this on startup) |
| Queue | ElastiCache Redis | `REDIS_URL=redis://<endpoint>:6379/0` |
| Files | S3 | `STORAGE_BACKEND=s3`, `S3_BUCKET=...`; task role needs `s3:GetObject/PutObject/DeleteObject` |
| Secrets | Secrets Manager | Injected as env vars in the task definition |
| Logs | CloudWatch Logs | `awslogs` log driver; the API logs latency/tokens/cost per answer |
| CI/CD | GitHub Actions | On push to main: test → build → push to ECR → `aws ecs update-service --force-new-deployment` |

Push images to ECR:
```bash
aws ecr create-repository --repository-name documind-api
aws ecr get-login-password --region ap-south-1 | docker login --username AWS --password-stdin <acct>.dkr.ecr.ap-south-1.amazonaws.com
docker build --platform linux/amd64 -t <acct>.dkr.ecr.ap-south-1.amazonaws.com/documind-api:latest .
docker push <acct>.dkr.ecr.ap-south-1.amazonaws.com/documind-api:latest
```
(`--platform linux/amd64` matters when building on an Apple Silicon Mac for x86 Fargate.)

Rough monthly cost at demo scale: RDS db.t4g.micro ~$15, ElastiCache t4g.micro ~$12, ALB ~$18, Fargate 3 small
tasks ~$30. That's ~$75/month, which is why Option 1 is better for a demo.

### Interview talking points
- **Why a separate worker?** OCR and embedding take seconds to minutes; the API returns 202 immediately and
  scales independently of the workers. Jobs survive API restarts and are retried with backoff.
- **Why S3, not local disk?** Fargate tasks are ephemeral and the API and worker run on different machines.
- **Scaling retrieval:** pgvector HNSW is fine to roughly tens of millions of chunks; every query is filtered
  by `owner_id` (tenant isolation). Beyond that: partition by tenant, or move vectors to a dedicated store.
