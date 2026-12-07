# Automated Monitoring Stack (3+1 Quorum; Git + Docker + Ansible)

## Architecture Diagram

```mermaid
flowchart TB
    CN["Control Node (Outside Cluster)<br/>Git + Ansible + Vault"]

    subgraph OOB["Out-of-Band Hardware"]
        ILO["4× HPE iLO 4<br/>Temperature, fans,<br/>power supply, RAID"]
    end

    subgraph QUORUM["3-Node Monitoring Quorum Cluster (S1–S3 · Docker)"]
        subgraph S1["S1: Storage & UI (Quorum #1)"]
            S1_UI["Nginx → Grafana & Kibana<br/>(HTTPS :443)"]
            S1_PROM["Prometheus<br/>(Metrics DB :9090)"]
            S1_CORE["Kafka #1 (:9092 / :9093)<br/>Elasticsearch #1 (:9200 / :9300)"]
            S1_AG["Telegraf OS (:9273)<br/>rsyslog (Ubuntu)"]
        end

        subgraph S2["S2: Ingestion & Processing (Quorum #2)"]
            S2_COL["iLO Collector<br/>Telegraf SNMP + Python"]
            S2_LS["Logstash (Active)<br/>Log parsing"]
            S2_CORE["Kafka #2 (:9092 / :9093)<br/>Elasticsearch #2 (:9200 / :9300)"]
            S2_AG["Telegraf OS + iLO (:9273)<br/>rsyslog (Ubuntu)"]
        end

        subgraph S3["S3: Standby Node (Quorum #3)"]
            S3_LS["Logstash (Standby)<br/>Same Kafka consumer group"]
            S3_CORE["Kafka #3 (:9092 / :9093)<br/>Elasticsearch #3 (:9200 / :9300)"]
            S3_AG["Telegraf OS (:9273)<br/>rsyslog (Ubuntu)"]
        end
    end

    subgraph CLIENT["Client Layer (+ S5, S6...)"]
        S4["S4: Monitored Server<br/>Applications (Postgres / MySQL / stress-ng)<br/>Telegraf OS (:9273) · rsyslog (Ubuntu)"]
    end

    %% IaC Layer
    CN -.->|"SSH :22 (Ansible + Docker Compose)"| QUORUM
    CN -.->|"SSH :22"| S4

    %% OOB Hardware
    S2_COL -->|"SNMP :161 / REST :443 / SSH :22"| ILO

    %% Log Flow (rsyslog + iLO -> Kafka -> Logstash -> Elasticsearch)
    S4 -->|"OS logs (rsyslog → Kafka :9092)"| S2_CORE
    S2_COL -->|"iLO events (Kafka :9092)"| S2_CORE
    S1_CORE <-->|"Quorum & replication (:9093 / :9300)"| S2_CORE
    S2_CORE <-->|"Quorum & replication (:9093 / :9300)"| S3_CORE
    S1_CORE <-->|"Quorum"| S3_CORE
    S2_LS -->|"Pull Kafka / Push ES :9200"| S2_CORE
    S3_LS -.->|"Auto-failover on S2 failure"| S3_CORE

    %% Metrics Flow (Prometheus Pull)
    S1_PROM -->|"Scrape :9273 (OS + 4× iLO 4)"| S2_AG
    S1_PROM -->|"Scrape :9273 (OS)"| S3_AG
    S1_PROM -->|"Scrape :9273 (OS + app)"| S4
    S1_PROM -->|"Local :9273"| S1_AG

    %% Visualization & Alerting
    S1_UI -->|"Metrics"| S1_PROM
    S1_UI -->|"Logs"| S1_CORE
```

## Data Flow

1. **IaC Layer (Ansible + Git):** The Control Node deploys Docker containers (`docker-compose`) and configures native Ubuntu `rsyslog` on S1–S4 over SSH (`:22`).
2. **Metrics (Pull Model):** Telegraf on S1–S4 exposes OS metrics on `:9273`, while Telegraf on S2 additionally collects sensors from 4× HPE iLO 4. Prometheus on S1 scrapes metrics from all four servers every 15s.
3. **Logs & Events (Push → Kafka → ES):** Ubuntu `rsyslog` (`omkafka`) on S1–S4 and the iLO Python script on S2 ship logs to the 3-node Kafka cluster (`S1–S3`, `RF=3`, `ISR=2`). Logstash (active on S2, standby on S3) consumes from Kafka, parses the logs, and writes them to the 3-node Elasticsearch cluster (`S1–S3`, `replicas: 1`).
4. **Visualization & Alerting:** Nginx on S1 serves as a single HTTPS entry point for Grafana (queries Prometheus and ES, sends alerts) and Kibana (log search in ES).

## System Behavior on Server Failure

| Failure | Quorum (Kafka / ES) | Impact |
| :--- | :--- | :--- |
| **S1 Failure** | 2/3 · Operational (Yellow) | Prometheus, Grafana, and Kibana go offline. Kafka and ES continue storing logs on S2 + S3 with zero data loss. Grafana and Kibana can be quickly spun up on S3 via Ansible if needed (ES logs work immediately); Prometheus metrics are not scraped until S1 returns (solvable with a bonus Prometheus instance on S3). |
| **S2 Failure** | 2/3 · Failover → S3 | Logstash automatically fails over to S3 (same Kafka consumer group); Kafka, ES, and Prometheus OS metrics continue without interruption. Only iLO 4 polling stops (triggering a `no data` alert), which can be moved to S3 with a single Ansible command if needed. |
| **S3 Failure** | 2/3 · Transparent | ES transitions to yellow status, Kafka continues with 2 brokers (S1 + S2), and the UI, metrics, and collection continue uninterrupted. |
| **S4 Failure** | 3/3 · Healthy (Green) | Client-side failure — Grafana triggers an alert, while the independent iLO 4 chip reports hardware status via S2. The monitoring cluster (S1–S3) remains unaffected. |
| **Loss of 2 of S1–S3** | 1/3 · Halted | Quorum is lost — Kafka and ES intentionally halt writes to prevent split-brain (design boundary of a 3-node cluster). |
