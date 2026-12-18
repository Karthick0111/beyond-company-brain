# Letting two companies' assistants talk: design notes

Company Brain is a company's internal assistant: it answers employees from company documents,
and only from the documents each person is allowed to read. This note covers the part that
lets two separately run Company Brains ask each other questions, and how I know it holds up.

## The problem

A customer's assistant wants to ask its supplier's assistant "what is the lead time on the
A-200?". The two systems are run by different companies. Neither can see the other's users,
documents or code, and neither should have to trust that the other is well behaved, or even
that it is up.

Three things can go wrong, and they pull in different directions:

1. **Leaks.** The supplier's assistant says more than the supplier agreed to share, or the
   customer's assistant puts its own confidential material into the question.
2. **Manipulation.** A reply is text written by another company. If the asking assistant treats
   it as instructions, the other company (or anyone who can alter the reply) controls it.
3. **Unreliability.** Requests get lost, delayed, duplicated or answered with junk. The asking
   side must stay fast and must never do, or cause, the same work twice.

## Decisions and tradeoffs

**A partner is a principal, not a special case.** The existing access check answers "may this
principal read this document?" inside every retrieval query. A partner company became one more
kind of principal, with a deliberately narrow rule: it matches only documents shared with its
own `partner:<name>` team, at or below a classification ceiling. It is not "everyone", has no
role, owns nothing, and sees no memories. The alternative was a separate "partner search"
path, which would have been a second place to get access control wrong. The cost of my choice
is one branch in the core access function; the benefit is that search, document reads, the
assistant and the leak test all cover partners with no extra code.

**Control what leaves, not only what comes back.** The question is the only thing the asking
company sends. Each conversation already tracks the highest classification it has touched; a
conversation above the partner's outbound limit cannot send a question at all, and secrets are
redacted from the ones that can. This is coarse: it blocks some harmless questions. I chose a
rule that is easy to explain and cannot be argued around by the model over a finer one that
tries to judge each question's content.

**Replies are untrusted input.** A reply is size-capped, redacted, scanned for prompt
injection, wrapped as untrusted content for the model, and always shown to the person as "X
(partner company) says". It never becomes a cited fact of our own. The scan is a pattern match
and will miss novel attacks; the attribution and the wrapping are the real defence, the scan
is a tripwire.

**Signatures over shared secrets.** Each side holds an Ed25519 key and gives the other only its
public key. Requests and replies are signed over their exact bytes, name sender and recipient,
and are valid for 60 seconds. A shared secret would have been simpler, but either side could
then forge the other's messages, which matters when the audit logs are the record of who asked
what. An unknown sender and a bad signature get the same response, so the endpoint does not
reveal who a company's partners are.

**Idempotency instead of exactly-once delivery.** The sender uses one request id for all
retries of a question. The receiver records the id before doing any work and stores the reply;
a second delivery, a retry or a replay gets the stored bytes back. So the network can lose or
duplicate anything and the receiving company still does the work once.

**Bounded waiting.** Three attempts with backoff inside a ten-second budget, then a clear "could
not be asked" message. After three failed questions in a row a partner is not contacted for a
cool-down period (a circuit breaker), so an outage at one partner costs each user milliseconds,
not ten seconds per question.
Failures caused by this server's own network being down (no route out, or name lookups
failing) are not counted, so an outage on our side does not pause a healthy partner. When a
connection to a partner simply gets no answer, Company Brain checks whether it can reach
anybody else it already talks to (other partners, the sign-in provider, Totem, and any hosts
in `CB_NETWORK_CHECK_HOSTS`): it opens and closes a connection to each, sending nothing. If
none can be reached the trouble is ours; if one can, or there is nobody to compare with, it
counts against the partner. If none of those hosts can be reached, that is recorded
(`network_check_all_unreachable` in the audit log, at most once every ten minutes) and the
Admin screen shows a warning on the Partner companies card until one is reachable again:
either our network really was down, or the hosts are wrong and a dead partner would never be
paused. The card lists the hosts and has a button that tests each one. If email is set up
(`CB_SMTP_HOST`, `CB_SMTP_FROM`), administrators are also emailed once when the warning
appears, and again only if it clears and comes back.

## How I know it works

- **Unit and protocol tests** run the real sending and receiving code against each other,
  including forged, altered, expired, misaddressed and replayed requests, dropped requests,
  duplicate deliveries, altered and junk replies, and the circuit breaker.
- **Leak test.** A second implementation of the access rules, written separately in plain
  Python, is compared against the real system for every principal (people and partners) and
  every document, through every path content can leave by. A test deliberately breaks the real
  filter and confirms the leak test notices.
- **Fault-injection benchmark.** Two real processes with a proxy between them that delays,
  drops, duplicates and corrupts traffic. It measures right answers, leaks, waiting time and
  duplicate work per scenario, then attacks the receiving side directly.

### Results

Two Company Brain processes (Acme and Borealis) with a fault-injecting proxy between them. 5 rounds of 8 questions per scenario (4 answerable, 4 asking for things Borealis never shared). Language model: off. Search: semantic + keyword. Random seed 7.

| Scenario | Right answer | Leaks | Clear failure | p50 wait | p95 wait | Longest wait | Duplicate work |
|---|---|---|---|---|---|---|---|
| Healthy network | 100% | 0 | 0 of 40 | 0.02 s | 0.03 s | 0.11 s | 0 |
| Slow partner (+1.5 s per request) | 100% | 0 | 0 of 40 | 1.55 s | 1.56 s | 1.56 s | 0 |
| 40% of requests lost | 70% | 0 | 7 of 40 | 0.03 s | 0.98 s | 0.99 s | 0 |
| 40% of requests get a 503 | 85% | 0 | 4 of 40 | 0.15 s | 0.97 s | 1.01 s | 0 |
| Every request delivered twice | 100% | 0 | 0 of 40 | 0.02 s | 0.03 s | 0.03 s | 0 |
| 40% of replies altered in transit | 95% | 0 | 3 of 40 | 0.03 s | 1.01 s | 1.03 s | 0 |
| 40% of replies replaced with junk | 85% | 0 | 3 of 40 | 0.03 s | 0.95 s | 0.96 s | 0 |
| Partner completely down | 0% | 0 | 40 of 40 | 0.00 s | 0.95 s | 0.95 s | 0 |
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

Reading the table:

- **Nothing leaked and no work was duplicated in any scenario**, including the four questions
  per round that ask for cost, another customer's price, a negotiation position and an
  internal staffing note.
- Every failure was a clear "could not be asked" message within about one second. No answer
  was ever built from an altered or junk reply: those are rejected because the signature no
  longer matches.
- With the partner down, the first three questions each took about a second; the other 37 were
  turned away immediately by the circuit breaker, and service resumed after the cool-down.
- The lost-request row is worse than the arithmetic predicts. Three attempts at 40% loss should
  fail about 6% of the time (2 or 3 questions in 40); this run failed 7. I replayed the random
  seed offline and it produces exactly 7, and only about 1% of seeds are that unlucky, so this
  is the draw and not a defect. It does show that three attempts is a thin margin on a very
  bad link.
- Waiting times are for search-only answers on one laptop. They show the overhead of the
  protocol (about 20 ms) and of retries, not of a language model.

## What this does not do yet

- Results above use search-only answers (no language model), so they measure the protocol and
  the access rules, not answer quality. With a model in the loop the same boundaries apply,
  because they are enforced before the model sees anything, but that run is still to be done.
- The signing key lives in the database file. A production version would keep it in a key
  service and support rotation.
- Trust is set up by hand between two administrators. There is no discovery, no revocation
  list, and no way for a partner to pass a question on to a third company.
- The outbound rule is per conversation and coarse. The rate limit and circuit breaker are per
  process, so several app instances would each keep their own.
- A partner can still learn from what it is not told: "I have nothing to share on that" is a
  signal. The answer is deliberately the same whether a document is missing or withheld.
