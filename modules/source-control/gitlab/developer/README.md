# Product GitLab agents

A new issue or issue comment mentioning `@agent-codex-developer` starts the
shared native Codex worker. It reads the issue, implements the task, runs the
relevant tests, pushes an agent branch and opens a ready merge request. Progress
updates edit one GitLab issue note and stream to the existing Agent Activity
screen. Completion requires a pushed commit and a non-draft MR with code changes
at that commit; an acknowledgement or task-board-only change cannot complete it.

Registration binds the GitLab instance and numeric project ID to an ADP tenant,
Product and Project. Admission checks the current Product team and workspace
membership through the managed GitLab home. It writes immutable `ProjectRun`
attribution before publishing the protected execution and Activity record.
The worker, model calls and own-run services recheck this authorization.
GitLab work is serialized by an instance-qualified FIFO issue group and the
existing pod-bound task lease; it does not use GitHub's numeric repository IDs.

The coding process receives a project access token with Developer access, never
the instance administrator token. Credentials remain outside the checkout, Git
only receives them for the exact registered remote, and redirects are refused.
The home reconciler preserves only the registered project bot; removing the
registration or retiring the Product removes its direct project membership.

## Deployment

1. Use `infra` with a separate backend key per environment. Review/apply the
   secret containers, exact gateway reads and home-reconciler registration read.
   Secret values are written by setup, never stored in Terraform. Reconcile any
   coordinator-created resources by import and require an ordinary zero plan.
2. Merge and deploy the gateway/home-reconciler, shared worker and webhook code.
   Existing source, account and protected deployment requirements still apply.
3. Run `configure.py --config CONFIG --output EVIDENCE` as an existing authorized
   GitLab setup operator. The config names `account_id`, `region`, `environment`,
   `instance`, `tenant_id`, `product_id`, `adp_project_id`, `gitlab_project_id`,
   `group_id`, `repository`, `producer_role`, `webhook_function` and `webhook_url`.
   Setup verifies the private repository and Product namespace marker, registers
   its Developer token and preserves unrelated model-root bindings.
4. Merge the generated `gateway-model-root-bindings.json` into the complete
   gateway Terraform inputs. Refresh/replan that original backend and reload the
   gateway's existing SSM-derived `ADP_MODEL_ROOT_BINDINGS` configuration.
   Enable `gitlab_project_registry_enabled` in the complete webhook stack inputs
   and deploy its configuration; preserve the existing legacy registry token.
   For an existing installation whose whole webhook infrastructure rollout is
   held, separately authorized scoped GitLab maintenance can use
   `configure-ingress.py --config CONFIG --plan PLAN`, inspect the exact plan,
   then repeat with `--apply` from clean merged source. It changes only the three
   GitLab admission variables with a revision precondition and verifies all other
   Lambda configuration and code remain intact. Reconcile the original Terraform
   backend afterward; the whole-module hold remains in force.
5. Run the same setup command with `--activate` to configure only the selected
   project's issue/note webhook. Allow up to 60 seconds for ingress secret cache
   refresh. The receipt contains identity/expiry information but no credentials.
6. Create a real issue with acceptance criteria and the mention. Verify the EKS
   job, GitLab progress note, substantive branch/MR diff and actual tests, global
   and Product Agent Activity attribution, transcript and terminal worker exit.
   Leave the resulting MR open for review.

Tokens expire after 30 days. Setup refuses to silently rotate an existing token
within a day of expiry: rotation changes the registered bot identity and must be
scheduled between active runs, with the same source-managed registration and
offboarding checks. A revoked or expired credential fails closed.


## Select Codex personas

All native Codex personas use the same worker image, protected Product identity,
model access and global/Product Activity screens. After deploying compatible
source, select the personas allowed for an existing registration:

```sh
python3 personas.py --config CONFIG --expected-version VERSION --output EVIDENCE \
  --personas agent-codex-developer agent-codex-architect agent-codex-product \
  agent-codex-intent-refinement agent-codex-reviewer agent-codex-pm
```

`VERSION` is the current version of the existing model-root SSM parameter.
The selection replaces only this Product repository's persona list, preserving
credentials, repository identity and unrelated roots. Reconcile the generated
`gateway-model-root-bindings.json` with the complete original gateway inputs,
reload the SSM-derived gateway configuration and verify all serving replicas
before sending mentions. Re-running `configure.py` preserves this selection.

| Mention | GitLab behavior |
| --- | --- |
| `@agent-codex-developer` | Implements an issue and publishes a tested, ready MR. |
| `@agent-codex-architect` | Produces a design MR and can create linked stories when requested. |
| `@agent-codex-product` | Publishes requirements and acceptance criteria on the issue. |
| `@agent-codex-intent-refinement` | Refines intent and records unresolved questions on the issue. |
| `@agent-codex-reviewer` | Accepts human MR-note mentions; human branches receive read-only review, while recognized agent branches use the shared review/fix/test/merge controls. |
| `@agent-codex-pm` | Delegates eligible linked children to Codex Developer and records invocation receipts. |
| `@agent-codex-operations` | Repairs and verifies CI within a separately registered, expiring scope. |

Reviewer notes are agent findings, not formal GitLab approvals. Native CI,
permissions and approval requirements still control merges.

PM rechecks current team membership, parent links, dependencies and existing MRs
before dispatch. A root can delegate at most four children, with two concurrent
children and one generation; children cannot delegate further. Delivery-flow
stories retain their accepted graph assignment. GitLab Free dependencies use a
native related-issue link plus `<!-- adp-blocked-by:ISSUE_IID -->` in the child
body. Missing links and open blockers prevent dispatch. Existing native Premium
blocking relationships are also read.

To enable Operations, add `agent-codex-operations` to the selection and an
`operations` object to the private config: exact `issue`, target `ref`, approved
`base_sha`, allowed file `paths`, `retry_job_ids`, required `acceptance_jobs`,
`allow_merge` and a timezone-qualified `expires_at` within the next 24 hours.
The deployment owns this scope; issue text cannot grant it. Operations can only
retry explicitly listed failed jobs and cannot inject deployment variables or
create arbitrary pipelines. Merging requires both the registered permission and
native GitLab checks. Completion requires the named jobs to pass on the actual
target commit; this is CI evidence, not independent cloud-deployment verification.
