from lib.gitlab_result import published_result


def test_report_persona_completes_only_for_its_own_issue_and_invocation():
    envelope = {'message_id': 'run', 'source_ref': {'repo': 'tenant/product/repo', 'issue': 12}}
    link = 'https://adp.example/gitlab/tenant/product/repo/-/issues/12#note_9'
    metadata = {'session_completed': True, 'codex_persona_report': True,
                'codex_persona_invocation': 'run', 'outcome_comment_url': link}
    for persona in ['agent-codex-product', 'agent-codex-intent-refinement', 'agent-codex-pm']:
        assert published_result(persona, metadata, envelope, 'https://adp.example/gitlab') == link
        for change in [{'codex_persona_invocation': 'other'}, {'session_completed': False},
                       {'outcome_comment_url': link.replace('/12#', '/13#')},
                       {'outcome_comment_url': link.replace('adp.example', 'other.example')}]:
            assert published_result(persona, metadata | change, envelope, 'https://adp.example/gitlab') is None
    assert published_result('agent-codex-developer', metadata, envelope, 'https://adp.example/gitlab') is None


def test_architect_requires_a_completed_mr_in_the_bound_repository():
    envelope = {'message_id': 'run', 'source_ref': {'repo': 'tenant/product/repo', 'issue': 12}}
    link = 'https://adp.example/gitlab/tenant/product/repo/-/merge_requests/5'
    metadata = {'completion': 'complete', 'pr_url': link}
    assert published_result('agent-codex-architect', metadata, envelope, 'https://adp.example/gitlab') == link
    assert published_result('agent-codex-architect', metadata | {'completion': 'incomplete'}, envelope, 'https://adp.example/gitlab') is None
    assert published_result('agent-codex-architect', metadata | {'pr_url': link.replace('/product/', '/elsewhere/')}, envelope, 'https://adp.example/gitlab') is None


def test_reviewer_completion_requires_own_target_and_a_delivered_verdict():
    envelope = {'message_id': 'run', 'source_ref': {'repo': 'tenant/product/repo', 'issue': 12, 'pr': 12}}
    link = 'https://adp.example/gitlab/tenant/product/repo/-/merge_requests/12#note_9'
    metadata = {'session_completed': True, 'review_invocation': 'run', 'review_result': {'status': 'read_only_reviewed'}, 'outcome_comment_url': link}
    assert published_result('agent-codex-reviewer', metadata, envelope, 'https://adp.example/gitlab') == link
    for change in [{'review_invocation': 'other'}, {'review_result': {'status': 'stale'}},
                   {'outcome_comment_url': link.replace('/merge_requests/', '/issues/')}, {'session_completed': False}]:
        assert published_result('agent-codex-reviewer', metadata | change, envelope, 'https://adp.example/gitlab') is None
