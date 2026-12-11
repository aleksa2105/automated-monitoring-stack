# Automated Monitoring Stack (3+1 Quorum; Git + Docker + Ansible)

## Quick Start (Ansible + Docker Compose)

All services deploy isolated under `/opt/monitoring/` (Compose project `mtel_monitoring`) with explicit container memory limits and `+5` shifted ports:

```bash
# 0. Prepare per-host SSH credentials locally (gitignored)
cp group_vars/vault.yml.example group_vars/vault.yml
# Edit group_vars/vault.yml with S1–S4 SSH credentials (optionally: ansible-vault encrypt group_vars/vault.yml)

# 1. Run non-destructive pre-flight checks (shifted ports, RAM, /opt disk)
ansible-playbook -i inventory.ini deploy.yml --tags preflight

# 2. Deploy the monitoring stack across S1–S4 (idempotent)
ansible-playbook -i inventory.ini deploy.yml

# 3. Stop / start an individual server's monitoring stack (e.g., s1, s2, s3, or s4) for failure simulation
ansible s2 -i inventory.ini -b -m command -a "chdir=/opt/monitoring docker compose -p mtel_monitoring stop"
ansible s2 -i inventory.ini -b -m command -a "chdir=/opt/monitoring docker compose -p mtel_monitoring start"

# 4. Activate S3 standby profiles on S1 or S2 failure, and failback after recovery
ansible-playbook -i inventory.ini failover.yml --tags failover_s1
ansible-playbook -i inventory.ini failover.yml --tags failover_s2
ansible-playbook -i inventory.ini failover.yml --tags failback

# 5. Trigger bounded 90s single-core CPU load on S4 (1.0 CPU / 512m RAM cgroup cap)
ansible s4 -i inventory.ini -b -m command -a "chdir=/opt/monitoring docker compose -p mtel_monitoring --profile stress up -d stress"

# 6. Teardown (removes only mtel_monitoring containers, profiles, networks & /opt/monitoring)
ansible-playbook -i inventory.ini teardown.yml
```

*(If `group_vars/vault.yml` is encrypted with `ansible-vault`, append `--ask-vault-pass` to each `ansible-playbook` command.)*

---

## Architecture Diagram
<img width="982" height="904" alt="image" src="https://github.com/user-attachments/assets/844c57d1-0d70-48a2-85f9-f680f1ce3e56" />


## Data Flow

1. **IaC Layer (Ansible + Git):** The Control Node deploys strictly isolated Docker Compose stacks under `/opt/monitoring/` across S1–S4 over SSH (`:22`), shifting all host-exposed ports by **+5** to prevent conflicts on shared hardware with zero host config pollution.
2. **Metrics (Pull Model):** Telegraf on S1–S4 exposes OS metrics on `:9278`, while Telegraf on S2 additionally polls sensors from 4× HPE iLO 4 (`/redfish/v1/`). Prometheus on S1 (`:9095`) scrapes metrics from all four servers every 5s (with a standby Prometheus instance configured on S3).
3. **Logs & Events (Push → Kafka → ES):** Containerized **Filebeat** (mounting `/var/log` read-only) on S1–S4 and the iLO Python collector on S2 push logs to the 3-node Kafka cluster (`S1–S3:9097`, `RF=3`, `ISR=2`). Logstash (active on S2, hot standby on S3 in the same consumer group) parses logs and writes them to the 3-node Elasticsearch cluster (`S1–S3:9205`, `replicas: 1`).
4. **Visualization & Alerting:** Nginx on S1 (`:448`) acts as a single HTTPS entry point for Grafana (queries Prometheus and ES, sends alerts) and Kibana (log search in ES), with standby UI containers ready on S3.

## System Behavior on Server Failure

| Failure | Quorum (Kafka / ES) | Impact & Standby Failover |
| :--- | :--- | :--- |
| **S1 Failure** | 2/3 · Operational (Yellow) | Kafka and ES continue storing logs on S2 + S3 with zero data loss. Standby **Prometheus, Grafana, Kibana, and Nginx (`:448`)** take over on **S3** (activated via Ansible profile or kept warm), restoring UI and metrics scraping. |
| **S2 Failure** | 2/3 · Failover → S3 | **Logstash** on S3 automatically takes over Kafka consumption via the shared consumer group; Kafka, ES, and Prometheus OS metrics continue without interruption. **iLO 4 Collector** on S3 is enabled via a single Ansible command to resume hardware polling without duplicate OOB queries. |
| **S3 Failure** | 2/3 · Transparent | ES transitions to yellow status, Kafka continues with 2 brokers (S1 + S2), and all active UI, metrics, and log ingestion pipelines continue uninterrupted. |
| **S4 Failure** | 3/3 · Healthy (Green) | Client-side failure — Grafana triggers an alert while the out-of-band HPE iLO 4 chip reports hardware status via S2. The monitoring cluster (`S1–S3`) remains unaffected. |
| **Loss of 2 of S1–S3** | 1/3 · Halted | Quorum is lost — Kafka and ES intentionally halt writes to prevent split-brain (design boundary of a 3-node cluster). |

---

## Port Offset Policy (+5)

To avoid port collisions with other teams sharing the physical servers, all host-exposed service ports are shifted by **+5** from their defaults:

| Service | Default Port | Shifted Host Port (+5) | Exposure |
| :--- | :---: | :---: | :--- |
| **Nginx (HTTPS UI Entry)** | `443` | **`448`** | External (Users / Team) |
| **Prometheus** | `9090` | **`9095`** | Internal / Nginx |
| **Kafka (Client / Broker)** | `9092` | **`9097`** | Quorum (`S1–S3`) + Clients (`S4`) |
| **Kafka (KRaft Controller)** | `9093` | **`9098`** | Quorum (`S1–S3`) only |
| **Elasticsearch (HTTP API)** | `9200` | **`9205`** | Quorum (`S1–S3`) only |
| **Elasticsearch (Transport)** | `9300` | **`9305`** | Quorum (`S1–S3`) only |
| **Telegraf Prometheus Exporter** | `9273` | **`9278`** | Scraped by Prometheus (`S1`, standby `S3`) |
| **OOB HPE iLO 4 (SNMP / REST / SSH)** | `161 / 443 / 22` | **`161 / 443 / 22`** *(Hardware fixed)* | Out-of-Band Management Network |
