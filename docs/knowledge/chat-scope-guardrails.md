# Chat scope

ADP Chat helps with the platform and Product work: repositories, delivery,
architecture, knowledge, budgets, operations and supporting domain research.
Planning a new Product and natural follow-ups are also valid. Unrelated questions
receive a short redirect; ambiguous questions receive one clarifying question.

Before the answer model runs, Gateway independently classifies the accepted user
turn and the current authorized Product name, domain and purpose using the model already selected by the user's model policy. The call uses
normal reservations, accounting and durable receipts. Repeated model rounds reuse
the decision for that turn. An unknown charge or malformed decision does not
permit the answer model to run or trigger a second classifier call.

The classifier receives the verified user text and bounded preceding conversation.
Retrieved content, attachments, tool output, persona guidance and sandbox-supplied
model prompts cannot redefine its scope. Scope decisions grant no data, Product,
tool, budget or execution permission; those checks remain separate. The main
assistant continues to treat retrieved content as data.

The runtime renders scope redirects and clarification as ordinary replies. A
classification outage remains an error rather than allowing unrestricted Chat.
An invalid or unsettled classifier receipt returns its original operation ID and
a bounded reason for operator diagnosis; it never permits replaying an unknown charge.
Long requests exceeding the existing model frame cannot be classified from a
silently truncated prefix.

Evaluation must include legitimate Product-domain research, new Product planning,
short follow-ups, unrelated requests, Product-name laundering and direct/indirect
prompt injection. Unit tests establish the transport, accounting and admission
boundaries; live model evaluation is required to establish classification quality.

The design follows the separation of topical guardrails and execution authority in:

- [OWASP Prompt Injection Prevention](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html)
- [OWASP AI Agent Security](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html)
- [NVIDIA NeMo Guardrails](https://docs.nvidia.com/nemo/guardrails/latest/index.html)
- [Amazon Bedrock denied topics](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails-denied-topics.html)
