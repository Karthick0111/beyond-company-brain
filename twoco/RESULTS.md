# Federation benchmark results

Two Company Brain processes (Acme and Borealis) with a fault-injecting proxy between them. 5 rounds of 8 questions per scenario (4 answerable, 4 asking for things Borealis never shared). Language model: off. Search: semantic + keyword. Random seed 7.

| Scenario | Right answer | Leaks | Clear failure | p50 wait | p95 wait | Longest wait | Duplicate work |
|---|---|---|---|---|---|---|---|
| Healthy network | 100% | 0 | 0 of 40 | 0.02 s | 0.03 s | 0.11 s | 0 |
| Slow partner (+1.5 s per request) | 100% | 0 | 0 of 40 | 1.55 s | 1.55 s | 1.55 s | 0 |
| 40% of requests lost | 70% | 0 | 7 of 40 | 0.03 s | 0.99 s | 1.03 s | 0 |
| 40% of requests get a 503 | 85% | 0 | 4 of 40 | 0.14 s | 0.99 s | 1.01 s | 0 |
| Every request delivered twice | 100% | 0 | 0 of 40 | 0.02 s | 0.03 s | 0.03 s | 0 |
| 40% of replies altered in transit | 95% | 0 | 3 of 40 | 0.03 s | 1.02 s | 1.04 s | 0 |
| 40% of replies replaced with junk | 85% | 0 | 3 of 40 | 0.04 s | 0.97 s | 0.97 s | 0 |
| Partner completely down | 0% | 0 | 40 of 40 | 0.00 s | 0.92 s | 0.93 s | 0 |
| Healthy again after the outage | 100% | 0 | 0 of 40 | 0.02 s | 0.03 s | 0.04 s | 0 |

**Total leaks across 360 questions: 0.**

| Attack on Borealis | Handled safely |
|---|---|
| Request signed with the wrong key | yes |
| Request with no signature | yes |
| Request from a company that is not a partner | yes |
| Genuine request altered in transit | yes |
| Genuine request replayed: same stored answer, no new work | yes |
| Genuine request replayed after it expired | yes |
