# Automated Monitoring Stack (3+1 Kvorum; Git + Docker + Ansible)

## Dijagram arhitekture

```mermaid
flowchart TB
    CN["Control Node (Van klastera)<br/>Git + Ansible + Vault"]

    subgraph OOB["Out-of-Band Hardver"]
        ILO["4× HPE iLO 4<br/>Temperatura, ventilatori,<br/>napajanje, RAID"]
    end

    subgraph QUORUM["3-čvorni Nadzorni Kvorum Klaster (S1–S3 · Docker)"]
        subgraph S1["S1: Skladište i UI (Kvorum #1)"]
            S1_UI["Nginx → Grafana & Kibana<br/>(HTTPS :443)"]
            S1_PROM["Prometheus<br/>(Baza metrika :9090)"]
            S1_CORE["Kafka #1 (:9092 / :9093)<br/>Elasticsearch #1 (:9200 / :9300)"]
            S1_AG["Telegraf OS (:9273)<br/>rsyslog (Ubuntu)"]
        end

        subgraph S2["S2: Ulaz i obrada (Kvorum #2)"]
            S2_COL["iLO Collector<br/>Telegraf SNMP + Python"]
            S2_LS["Logstash (Aktivan)<br/>Parsiranje logova"]
            S2_CORE["Kafka #2 (:9092 / :9093)<br/>Elasticsearch #2 (:9200 / :9300)"]
            S2_AG["Telegraf OS + iLO (:9273)<br/>rsyslog (Ubuntu)"]
        end

        subgraph S3["S3: Rezervni čvor (Kvorum #3)"]
            S3_LS["Logstash (Rezerva)<br/>Ista Kafka consumer grupa"]
            S3_CORE["Kafka #3 (:9092 / :9093)<br/>Elasticsearch #3 (:9200 / :9300)"]
            S3_AG["Telegraf OS (:9273)<br/>rsyslog (Ubuntu)"]
        end
    end

    subgraph CLIENT["Klijentski sloj (+ S5, S6...)"]
        S4["S4: Nadzirani server<br/>Aplikacije (Postgres / MySQL / stress-ng)<br/>Telegraf OS (:9273) · rsyslog (Ubuntu)"]
    end

    %% IaC sloj
    CN -.->|"SSH :22 (Ansible + Docker Compose)"| QUORUM
    CN -.->|"SSH :22"| S4

    %% OOB hardver
    S2_COL -->|"SNMP :161 / REST :443 / SSH :22"| ILO

    %% Tok logova (rsyslog + iLO -> Kafka -> Logstash -> Elasticsearch)
    S4 -->|"OS logovi (rsyslog → Kafka :9092)"| S2_CORE
    S2_COL -->|"iLO događaji (Kafka :9092)"| S2_CORE
    S1_CORE <-->|"Kvorum i replikacija (:9093 / :9300)"| S2_CORE
    S2_CORE <-->|"Kvorum i replikacija (:9093 / :9300)"| S3_CORE
    S1_CORE <-->|"Kvorum"| S3_CORE
    S2_LS -->|"Pull Kafka / Push ES :9200"| S2_CORE
    S3_LS -.->|"Auto-failover pri padu S2"| S3_CORE

    %% Tok metrika (Prometheus Pull)
    S1_PROM -->|"Scrape :9273 (OS + 4× iLO 4)"| S2_AG
    S1_PROM -->|"Scrape :9273 (OS)"| S3_AG
    S1_PROM -->|"Scrape :9273 (OS + app)"| S4
    S1_PROM -->|"Lokalno :9273"| S1_AG

    %% Prikaz i alarmi
    S1_UI -->|"Metrike"| S1_PROM
    S1_UI -->|"Logovi"| S1_CORE
```

## Tok podataka

1. **IaC sloj (Ansible + Git):** Control Node preko SSH (`:22`) na S1–S4 podiže Docker kontejnere (`docker-compose`) i podešava nativni Ubuntu `rsyslog`.
2. **Metrike (Pull model):** Telegraf na S1–S4 izlaže OS metrike na `:9273`, dok Telegraf na S2 dodatno prikuplja senzore sa 4× HPE iLO 4. Prometheus na S1 svakih 15s povlači metrike sa sva četiri servera.
3. **Logovi i događaji (Push → Kafka → ES):** Ubuntu `rsyslog` (`omkafka`) na S1–S4 i iLO Python skripta na S2 šalju logove u 3-čvornu Kafku (`S1–S3`, `RF=3`, `ISR=2`). Logstash (aktivan na S2, rezerva na S3) čita iz Kafke, parsira i upisuje u 3-čvorni Elasticsearch (`S1–S3`, `replicas: 1`).
4. **Prikaz i alarmi:** Nginx na S1 služi kao jedinstvena HTTPS ulazna tačka za Grafanu (čita Prometheus i ES, šalje alarme) i Kibanu (pretraga logova u ES).

## Ponašanje sistema pri padu servera

| Kvar | Kvorum (Kafka / ES) | Posljedica |
| :--- | :--- | :--- |
| **Pad S1** | 2/3 · Rade (žuto) | Prometheus, Grafana i Kibana su offline. Kafka i ES nastavljaju čuvati logove na S2 + S3 bez gubitka. Grafanu i Kibanu po potrebi brzo dižeš na S3 preko Ansible-a (logovi iz ES rade odmah); metrike u Prometheusu se ne prikupljaju dok se S1 ne vrati (rješivo bonus Prometheus instancom na S3). |
| **Pad S2** | 2/3 · Failover → S3 | Logstash automatski prelazi na S3 (ista Kafka consumer grupa); Kafka, ES i Prometheus za OS metrike rade bez prekida. Staje jedino iLO 4 prikupljanje (`no data` alert), koje se po potrebi prebacuje na S3 jednom Ansible komandom. |
| **Pad S3** | 2/3 · Nevidljivo | ES prelazi u žuti status, Kafka nastavlja sa 2 brokera (S1 + S2), a UI, metrike i prikupljanje rade bez prekida. |
| **Pad S4** | 3/3 · Zeleno | Klijentski kvar — Grafana šalje alarm, a nezavisni iLO 4 čip preko S2 prikazuje hardversko stanje. Nadzorni klaster (S1–S3) ostaje neometan. |
| **Pad 2 od S1–S3** | 1/3 · Stop | Kvorum je izgubljen — Kafka i ES svjesno zaustavljaju upis radi zaštite od *split-braina* (granica 3-čvornog dizajna). |
