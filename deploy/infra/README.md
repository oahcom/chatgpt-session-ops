# Host Infrastructure Units & Templates

Managed systemd unit definitions and non-secret configuration templates for host infrastructure:

- `cloudflared/`: `cloudflared.service`, drop-ins, and `config.yml.example` (tunnel credentials JSON and `cert.pem` stay in `/etc/cloudflared/`, never committed).
- `keycloak/`: `keycloak.service`, `keycloak-import.service`, drop-in, `conf/`, and `keycloak.env.example` (secrets stay in `/etc/keycloak/keycloak.env`, never committed).
