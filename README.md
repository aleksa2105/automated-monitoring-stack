# Automated Monitoring Stack (3+1 Quorum; Git + Docker + Ansible)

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

---

## Architecture Diagram

```mermaid
flowchart TB
    CN["Control Node (Outside Cluster)<br/>Git + Ansible + Vault"]

    subgraph OOB["Out-of-Band Hardware"]
        ILO["4× HPE iLO 4<br/>Temperature, fans,<br/>power supply, RAID"]
    end

    subgraph QUORUM["3-Node Monitoring Quorum Cluster (S1–S3 · Docker)"]
        subgraph S1["S1: Storage & UI (Quorum #1)"]
            S1_UI["Nginx → Grafana & Kibana<br/>(HTTPS :448)"]
            S1_PROM["Prometheus<br/>(Metrics DB :9095)"]
            S1_CORE["Kafka #1 (:9097 / :9098)<br/>Elasticsearch #1 (:9205 / :9305)"]
            S1_AG["Telegraf OS (:9278)<br/>Filebeat (OS Logs)"]
        end

        subgraph S2["S2: Ingestion & Processing (Quorum #2)"]
            S2_COL["iLO Collector (Active)<br/>Telegraf Redfish/SNMP + Python"]
            S2_LS["Logstash (Active)<br/>Log parsing"]
            S2_CORE["Kafka #2 (:9097 / :9098)<br/>Elasticsearch #2 (:9205 / :9305)"]
            S2_AG["Telegraf OS + iLO (:9278)<br/>Filebeat (OS Logs)"]
        end

        subgraph S3["S3: Standby & Quorum Node (Quorum #3)"]
            S3_UI["Nginx + Grafana & Kibana (Cold Standby)<br/>(HTTPS :448 · Activated on S1 failure)"]
            S3_PROM["Prometheus (Standby)<br/>(Metrics DB :9095)"]
            S3_COL["iLO Collector (Cold Standby)<br/>(Activated on S2 failure)"]
            S3_LS["Logstash (Hot Standby)<br/>Same Kafka consumer group"]
            S3_CORE["Kafka #3 (:9097 / :9098)<br/>Elasticsearch #3 (:9205 / :9305)"]
            S3_AG["Telegraf OS (:9278)<br/>Filebeat (OS Logs)"]
        end
    end

    subgraph CLIENT["Client Layer (+ S5, S6...)"]
        S4["S4: Monitored Server<br/>Applications (Postgres / MySQL / stress-ng)<br/>Telegraf OS (:9278) · Filebeat (OS Logs)"]
    end

    %% IaC Layer
    CN -.->|"SSH :22 (Ansible + Docker Compose)"| QUORUM
    CN -.->|"SSH :22"| S4

    %% OOB Hardware
    S2_COL -->|"SNMP :161 / Redfish :443 / SSH :22"| ILO
    S3_COL -.->|"Standby Failover (SNMP/Redfish/SSH)"| ILO

    %% Log Flow (Filebeat + iLO -> Kafka -> Logstash -> Elasticsearch)
    S4 -->|"OS logs (Filebeat → Kafka :9097)"| S2_CORE
    S2_COL -->|"iLO events (Kafka :9097)"| S2_CORE
    S1_CORE <-->|"Quorum & replication (:9098 / :9305)"| S2_CORE
    S2_CORE <-->|"Quorum & replication (:9098 / :9305)"| S3_CORE
    S1_CORE <-->|"Quorum"| S3_CORE
    S2_LS -->|"Pull Kafka :9097 / Push ES :9205"| S2_CORE
    S3_LS -.->|"Auto-failover on S2 failure"| S3_CORE

    %% Metrics Flow (Prometheus Pull)
    S1_PROM -->|"Scrape :9278 (OS + 4× iLO 4)"| S2_AG
    S1_PROM -->|"Scrape :9278 (OS)"| S3_AG
    S1_PROM -->|"Scrape :9278 (OS + app)"| S4
    S1_PROM -->|"Local :9278"| S1_AG
    S3_PROM -.->|"Standby Scrape :9278 (S1–S4)"| S2_AG

    %% Visualization & Alerting
    S1_UI -->|"Metrics"| S1_PROM
    S1_UI -->|"Logs"| S1_CORE
    S3_UI -.->|"Standby UI"| S3_PROM
    S3_UI -.->|"Standby Logs"| S3_CORE
```

## Data Flow

1. **IaC Layer (Ansible + Git):** The Control Node deploys strictly isolated Docker Compose stacks under `/opt/monitoring/` across S1–S4 over SSH (`:22`), shifting all host-exposed ports by **+5** to prevent conflicts on shared hardware with zero host config pollution.
2. **Metrics (Pull Model):** Telegraf on S1–S4 exposes OS metrics on `:9278`, while Telegraf on S2 additionally polls sensors from 4× HPE iLO 4 (`/redfish/v1/`). Prometheus on S1 (`:9095`) scrapes metrics from all four servers every 15s (with a standby Prometheus instance configured on S3).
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

# 3. Activate S3 standby profiles on S1 or S2 failure, and failback after recovery
ansible-playbook -i inventory.ini failover.yml --tags failover_s1
ansible-playbook -i inventory.ini failover.yml --tags failover_s2
ansible-playbook -i inventory.ini failover.yml --tags failback

# 4. Trigger bounded 90s single-core CPU load on S4 (1.0 CPU / 512m RAM cgroup cap)
ansible s4 -i inventory.ini -b -m command -a "chdir=/opt/monitoring docker compose -p mtel_monitoring --profile stress up -d stress"

# 5. Teardown (removes only mtel_monitoring containers, profiles, networks & /opt/monitoring)
ansible-playbook -i inventory.ini teardown.yml
```

*(If `group_vars/vault.yml` is encrypted with `ansible-vault`, append `--ask-vault-pass` to each `ansible-playbook` command.)*
