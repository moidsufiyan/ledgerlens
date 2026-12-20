# LedgerLens Seeded Ground Truth (Seed = 42, As of 2026-12-20)

- Total rows: 50,699 (customers: 1,000 | subscriptions: 1,000 | invoices: 5,825 | cloud_usage_daily: 39,928 | deployments: 2,946)

| Anomaly | Date / Window | Count | Amount |
| :--- | :--- | :--- | :--- |
| GPU spike (`ml-inference` v2.14) | 2026-11-29 to 2026-12-05 | 7 days | $4,200.00 excess |
| Duplicate paid invoices (`Pro`) | 2026-11-15 | 40 extra | $7,960.00 overbilled |
| Enterprise churn (`eu-west`) | 2026-11-05 to 2026-11-11 | 5 -> 20 | $29,980.00 lost MRR |
| Weekend staging (`staging-analytics`) | 2026-06-20 to 2026-12-20 | 54 days / 0 deploys | $32,400.00 spend |
| Starter payment failures | 2026-11-05 | 20/400 -> 160/400 | $7,840.00 unpaid |