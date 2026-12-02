import type { SharedProductProfile } from '@/services/products';

type Props = {
  configuration: SharedProductProfile['gitlab_ci'];
  disabled: boolean;
  onSave: (environmentIds: string[]) => void;
};

export default function ProductGitlabCi({ configuration, disabled, onSave }: Props) {
  const environments = configuration?.environments ?? [];
  const selected = environments.filter(environment => environment.authorized).map(environment => environment.id);
  return <section id="product-gitlab-ci" className="blueprint-card product-card space-y-3" aria-label="GitLab CI">
    <div><h2>GitLab CI</h2><p className="product-muted">Each repository defines its images, services and jobs in .gitlab-ci.yml.</p></div>
    <p className="product-muted">CI jobs need a group runner configured for this Product’s GitLab group. Ask your ADP administrator to confirm runner availability before your first pipeline; GitLab hosting and agent setup do not configure CI runners.</p>
    <fieldset disabled={disabled} className="space-y-2">
      <legend>AWS environments available to CI</legend>
      <p className="product-muted">Allow this Product’s jobs on protected branches and tags to use the environment’s connected AWS role. Credentials are temporary; no keys are stored in the repository.</p>
      {environments.map(environment => <label key={environment.id} className="flex items-center gap-2">
        <input type="checkbox" checked={environment.authorized} disabled={!environment.authorized && !environment.can_authorize}
          onChange={event => onSave(event.target.checked ? [...selected, environment.id] : selected.filter(id => id !== environment.id))} />
        <span>{environment.name}{!environment.authorized && !environment.can_authorize && ' · Connection owner must authorize access'}</span>
      </label>)}
      {!environments.length && <p className="product-muted">Add and verify an AWS environment above to make it available here. Build and test jobs do not need AWS access.</p>}
    </fieldset>
  </section>;
}
