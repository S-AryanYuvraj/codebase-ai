# AWS EC2 deployment

This guide deploys the service on a single EC2 instance with Docker
Compose and an Nginx reverse proxy. The repository is deploy-ready; no
public AWS demo is currently running.

## 1. Launch EC2
- Ubuntu 24.04, t3.small or similar, key pair you control.
- Security group inbound: 22 (SSH, your IP only), 80 (HTTP), 443 (HTTPS).
  Do NOT open 8000, 5432, or 6379 publicly; the app, PostgreSQL, and
  Redis bind to localhost and Nginx is the only public entry point.
- Allocate an Elastic IP if you want a stable address (optional, may cost).

## 2. Install Docker on EC2
```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2 nginx git
sudo usermod -aG docker $USER   # log out/in after this
```

## 3. Clone and configure
```bash
git clone <this-repo-url> app && cd app
cp .env.example .env
# Edit .env (never commit it):
#   POSTGRES_PASSWORD  required, no default; long and URL-safe
#                      (letters/digits/-/_), it is embedded in DATABASE_URL
#   APP_API_KEY        required before public exposure; long random value.
#                      Without it anyone can index/ask and spend LLM quota.
#   GEMINI_API_KEY     optional; empty = labelled local extractive fallback
docker compose up --build -d
curl http://127.0.0.1:8000/api/health
# Expect "store": "postgresql", "cache": "redis", "auth_required": true.
# If health shows sqlite/memory, PostgreSQL/Redis were unreachable and the
# app fell back -- check `docker compose logs` before going further.
```

## 4. Nginx reverse proxy
Copy `deploy/nginx.conf.example` to `/etc/nginx/sites-available/app`,
replace `your-domain.example`, symlink into sites-enabled, and remove the
default site if it conflicts, then:
```bash
sudo ln -s /etc/nginx/sites-available/app /etc/nginx/sites-enabled/app
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

## 5. HTTPS
Point DNS at the EC2 public IP, then use Certbot:
```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.example
```
If no domain is configured, serve HTTP only -- and keep `APP_API_KEY`
set, since the API key would otherwise travel in clear text. Prefer
HTTPS for anything beyond a short-lived test.

## 6. Verify and operate
```bash
docker compose ps
docker compose logs -f --tail=100
curl http://127.0.0.1:8000/api/health
```
Update: `git pull && docker compose up --build -d`.
Backups: the index lives in the `pgdata` volume and can be rebuilt by
re-indexing; back up `.env` securely instead (it holds the secrets).
Stop/cost control: `docker compose down`, and stop the EC2 instance in
the AWS console when not demoing. Check AWS billing; EC2/EBS/Elastic IP
can cost money outside free-tier limits.

## Architecture notes
EC2 runs Docker Compose; Nginx terminates public HTTP/HTTPS and proxies
to the app on localhost:8000; PostgreSQL and Redis stay private on the
host. This is a single-instance setup for a small deployment: one app
process, one index at a time, no horizontal scaling.
