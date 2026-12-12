# AWS EC2 deployment (deploy-ready, not live)

Status: deploy-ready only. This project has not been deployed to AWS yet;
do not claim a live AWS demo until the health check below passes on EC2.

Single EC2 instance + Docker Compose + Nginx reverse proxy. No load
balancer, no Terraform, no Ansible: one instance is the honest scale for a
demo, and every step here is manual and explainable in an interview.

## 1. Launch EC2
- Ubuntu 24.04, t3.small or similar, key pair you control.
- Security group inbound: 22 (SSH, your IP only), 80 (HTTP), 443 (HTTPS).
  Do NOT open 8000, 5432, or 6379 publicly; the app binds to localhost
  and Nginx is the only public entry point.
- Allocate an Elastic IP if you want a stable address (optional, may cost).

## 2. Install Docker on EC2
```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2 nginx git
sudo usermod -aG docker $USER   # log out/in after this
```

## 3. Clone and configure
```bash
git clone <this-repo-url> app && cd app
cp .env.example .env   # if present; then edit .env, never commit it
# Set GEMINI_API_KEY in .env (preferred, free tier). Empty key = mock fallback.
docker compose up --build -d
curl http://127.0.0.1:8000/api/health
```

## 4. Nginx reverse proxy
Copy `deploy/nginx.conf.example` to `/etc/nginx/sites-available/app`,
replace `your-domain.example`, symlink into sites-enabled, then:
```bash
sudo nginx -t && sudo systemctl reload nginx
```

## 5. HTTPS
Point DNS at the EC2 public IP, then use Certbot:
```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.example
```
No domain yet? Serve HTTP only and say so; do not claim HTTPS.

## 6. Verify and operate
```bash
docker compose ps
docker compose logs -f --tail=100
curl http://127.0.0.1:8000/api/health
```
Update: `git pull && docker compose up --build -d`.
Stop/cost control: `docker compose down`, and stop the EC2 instance in the
AWS console when not demoing. Check AWS billing; EC2/EBS/Elastic IP can cost
money outside free-tier limits.

## Interview explanation
EC2 runs Docker Compose; Nginx terminates public HTTP/HTTPS and proxies to
the app on localhost:8000; database/cache stay private on the host.
Scale path if traffic grows: move DB to RDS, cache to ElastiCache, run
multiple app instances behind an Application Load Balancer. That is future
work, not current setup.
