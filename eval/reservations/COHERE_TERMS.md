# Cohere: terms of use and data retention for the two models Eulen calls

Founder brief of 2026-11-11, item 5. This is a review of the published documents, not legal advice,
and it does not decide anything. **Whether these terms suit a product serving students stays a
founder decision** (architecture §28, §32.109, §32.110). The OpenRouter account settings were made by
the founder and are not part of this review.

## What Eulen sends, and how

| | `cohere/embed-5-fast` (Cohere API id `embed-v5.0-fast`) | `cohere/rerank-5-fast` (Cohere API id `rerank-v5.0-fast`) |
|---|---|---|
| Use in Eulen | The book-library page embedder (`VISUAL_EMBEDDING_MODEL`, §33.1 item 5) | The rerank stage (`RETRIEVAL_RERANKER_MODEL`, §10.5) |
| What a student's action sends | The student's question, embedded to rank book-library pages. The pages themselves are platform material, embedded at ingestion | The student's question and the text of up to 40 candidate passages: from the student's own uploaded documents, the book library, and web results (`eulen/knowledge/ranking.py`, `websearch.py`, `external/candidate_ranking.py`) |
| Route | OpenRouter only. Eulen has no Cohere account and no agreement with Cohere | The same |
| Sent on every call | `provider.data_collection = deny` (`GATEWAY_DATA_POLICY`): OpenRouter routes only to endpoints it classifies as not storing inputs non-transiently and not training on them. Both models answer under it (`probe/42825727336`) | The same |
| Zero data retention | **Not available.** A request demanding it is answered 404 (`probe/42825727336`), and neither model is in OpenRouter's zero-data-retention list of 1,078 endpoints (`cohere_terms/openrouter_2026-11-11.json`) | The same |

Cohere's documentation says how this traffic arrives: "Cohere is the provider for its models on
OpenRouter, so OpenRouter forwards your requests to the Cohere API." Both model pages list OpenRouter
as an availability channel beside the Cohere API, Microsoft Foundry and Amazon SageMaker.

## The documents, read on 2026-11-11

Each was read in full from Cohere's or OpenRouter's own site. Quotations are exact; the rest is
paraphrase.

| Document | Date it carries | What it says that bears on Eulen |
|---|---|---|
| [Terms of Use](https://cohere.com/terms-of-use) | Last updated September 7, 2022 | §4.1 gives Cohere the right to "access, collect, use, process, store, disclose and transmit any data", including "by sharing API data and finetuning data with third parties". §4.2: Cohere "is not responsible for any API data or finetuning data shared with third parties". No opt-out. Business use only, not "personal, family or household purposes". The user represents they have "reached the age of majority". §14.3(ix): no data that "contains information about an identifiable individual, other than as required by Cohere". §14.12: no use to build "a similar or competitive product". §14.2 bars making the solution available to "commercially exploit" it, undefined. §11: a Subscription Agreement prevails over these terms. §17: access "from third party systems" may require accepting their terms. Governed by Ontario and Canadian federal law |
| [Enterprise Data Commitments](https://cohere.com/data-usage-policy) | Last update December 5, 2025 | Covers "enterprise data of our commercial, paying customers" (on the SaaS platform, a card on file). Training opt-out is a dashboard toggle; the default is not stated. "We automatically delete logged prompts and generations after 30 days", unless law or a contract needs longer, or "unless your usage is flagged as potentially violating our terms". Zero data retention only for approved enterprise customers, by email to Cohere; it "does not affect usage data". On third-party cloud platforms "Cohere does not receive any customer inputs (prompts) or outputs (generations)"; OpenRouter is not named either way |
| [Privacy Policy](https://cohere.com/privacy) | Last updated May 1, 2026 | Applies to use "via a third-party platform that integrates Cohere Products using the Cohere API". Enterprise users "can control how we train on their data". Trial users and researchers: "We may use this input and output data to conduct research and development", after de-identification, and they are asked not to submit personal information. Retention "generally 30 days for Enterprise Users"; none stated for others. "Cohere Products are not intended to be used by minors (children) and are not for personal or household use." Infrastructure is GCP in the United States; transfers to Canada, the US and the UK. Jurisdiction addenda only for California and the EEA, UK and Switzerland. "Cohere is a Canadian company" |
| [Model Training Privacy Notice](https://cohere.com/model-training-privacy-notice) | Last update May 1, 2026 | Cohere "does not intentionally collect any personal information for the purpose of model training"; where a user permits training on inputs and outputs, personal data is stripped first. "Cohere Models are not for direct use by consumers" |
| [Usage Policy](https://docs.cohere.com/docs/usage-policy) | Updated 11/21/2024 | Developers "must outline and get approval for their use case". An application serving the public must disclose that users are "interacting with an AI system". An application that "interacts with minors" must comply with child-safety rules and add "age verification and content moderation". High-risk activities include automated determinations about individuals in domains such as "education", but "backoffice uses (e.g., document summarization, transcription, internal knowledge agents, etc.)" are excepted. "Academic dishonesty" is a prohibited deceptive practice |
| [Embed](https://docs.cohere.com/docs/cohere-embed) and [Rerank](https://docs.cohere.com/docs/rerank) model pages | None | API ids, languages (Arabic included in both), OpenRouter listed. **No licence, usage, training or retention terms on either page** |
| [Using Cohere models on OpenRouter](https://docs.cohere.com/docs/cohere-on-openrouter) | None | The forwarding statement above, and the model-id mapping. Nothing on training, retention or logging |
| [OpenRouter providers list](https://openrouter.ai/api/v1/providers) | None | Cohere's entry links the same Terms of Use and Privacy Policy, and lists headquarters as "US" (the Privacy Policy says Canada). No retention or training fields |
| [OpenRouter zero data retention](https://openrouter.ai/docs/guides/features/zdr.md) and [provider logging](https://openrouter.ai/docs/features/privacy-and-logging) | None | Where an endpoint's policy is unknown, OpenRouter "assume[s] that the endpoint both retains and trains on data". A provider's general policy "may differ from the specific policy for a given endpoint". The per-provider retention table the page refers to is not in the published text |
| [OpenRouter endpoint records](https://openrouter.ai/api/v1/models/cohere/embed-5-fast/endpoints) and the [zero-data-retention list](https://openrouter.ai/api/v1/endpoints/zdr) | Read 2026-11-11 14:40 UTC | Each model has one endpoint, served by Cohere, with no data-policy field. The ZDR list holds six Cohere-served endpoints (four third-party chat models, GLM, and `cohere/command-a-plus`), none of them these two. Saved in `cohere_terms/openrouter_2026-11-11.json` |

[Cohere's data-retention page](https://docs.cohere.com/docs/data-retention) answers 404; its retention
material is in the Enterprise Data Commitments.

## Conclusions

1. **What is established.** Both models are reached through OpenRouter, which forwards to the Cohere
   API. OpenRouter classifies both endpoints as not storing inputs non-transiently and not training
   on them, which is what `data_collection = deny` admits. Neither endpoint offers zero data
   retention. No Cohere page restricts embeddings or rerank scores specifically.
2. **What no published document settles.** Which of Cohere's regimes covers OpenRouter-forwarded
   traffic: the paying-customer commitments (30-day log deletion, training opt-out), the trial and
   research terms (inputs and outputs may be used for research after de-identification), or neither
   because OpenRouter is the customer. The 2022 Terms of Use, which OpenRouter links for Cohere, are
   broader than both: they grant data use and sharing with third parties with no opt-out, and a
   Subscription Agreement Eulen does not have would be what narrows them.
3. **The same answer for both models.** The terms are company-wide; the model pages carry none of
   their own. The difference is exposure: the reranker receives passage text from a student's own
   documents as well as the question, while the page embedder receives only the question.

## Risks

Ranked by consequence. None is a finding that Cohere does any of these things, only that the
documents permit them or do not rule them out.

| Risk | Why it is open | Consequence if it materialises |
|---|---|---|
| **Student content retained or used beyond answering the request.** | The Terms of Use (§4.1, §4.2) permit use and third-party sharing of API data; the 30-day deletion and the training opt-out are written for paying customers with a Cohere account, which Eulen is not | A student's question, and passages from their own documents, kept or reused outside Eulen's control. Eulen's privacy statements would have to say so, and a request to delete could not reach this copy |
| **Logs kept for up to 30 days, longer if flagged.** | Even under the enterprise commitments; zero data retention is not offered on these endpoints | The same content readable by Cohere's authorised staff and safety teams during that time |
| **Minors.** | The Privacy Policy says the products "are not intended to be used by minors", the Terms require the age of majority, and the Usage Policy asks applications that interact with minors for age verification. Eulen serves students and does not verify their age, so a student below the age of majority would be using a product built on these models | A use Cohere's documents say is not intended, unless Eulen confirms its users' ages or obtains Cohere's agreement |
| **Personal information about identifiable people.** | Terms §14.3(ix) prohibits sending it "other than as required by Cohere". Student documents and questions can contain names | A technical breach of the Terms on ordinary use |
| **Commercial use through a gateway.** | §14.2 ("commercially exploit", undefined) and §17 (third-party systems) leave unclear whether a product serving results to its own users needs Cohere's agreement | Access suspended under §22.1, which the product absorbs: both stages degrade to the ranking Eulen had before they were activated, never to an error (§10.5, §33.1 item 5) |
| **Use-case approval and AI disclosure.** | The Usage Policy requires approval of the use case and disclosure to the public that they are talking to an AI | An unapproved use: Eulen has no approval from Cohere for its use case |
| **Jurisdiction and transfer.** | Data is processed on GCP in the United States, with transfers to Canada and the UK; no addendum covers Jordan | A transfer of student data that Eulen's own privacy notice must describe |

## What would close it

- **Ask Cohere in writing** which regime covers OpenRouter-forwarded traffic, whether it is used for
  training or research, how long it is kept, and whether zero data retention can be extended to it.
- **Or contract with Cohere directly:** a Subscription Agreement and a data processing agreement
  (requested from privacy@cohere.com) would replace the 2022 terms with negotiated ones, and enterprise
  zero data retention could then be requested.
- **Or ask OpenRouter** for the retention and training row it holds for these two endpoints, which its
  published pages refer to but do not show.
- **Or replace the models** on a route that offers zero data retention. Both stages already degrade
  cleanly without them.

Until one of these is done and the founder decides, the code keeps `data_collection = deny` on every
call, and nothing in this review changes what is deployed.
