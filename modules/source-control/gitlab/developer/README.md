# Product GitLab developer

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
