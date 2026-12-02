"""Validate the result appropriate to a GitLab persona before acknowledging work."""
import re


def published_result(persona, metadata, envelope, instance):
    root = re.escape(instance.rstrip('/') + '/' + envelope['source_ref']['repo'] + '/-/')
    if persona == 'agent-codex-reviewer':
        link = str(metadata.get('outcome_comment_url', ''))
        review = metadata.get('review_result') or {}
        target = 'merge_requests' if envelope['source_ref'].get('pr') else 'issues'
        valid = (metadata.get('session_completed') is True and metadata.get('review_invocation') == envelope['message_id']
                 and review.get('status') in {'issue_reviewed', 'read_only_reviewed', 'approved', 'merged', 'changes_requested'}
                 and re.fullmatch(root + rf"{target}/{envelope['source_ref']['issue']}#note_[1-9][0-9]*", link))
    elif persona in {'agent-codex-product', 'agent-codex-intent-refinement', 'agent-codex-pm', 'agent-codex-operations'}:
        link = str(metadata.get('outcome_comment_url', ''))
        valid = (metadata.get('session_completed') is True and metadata.get('codex_persona_report') is True
                 and metadata.get('codex_persona_invocation') == envelope['message_id']
                 and re.fullmatch(root + rf"issues/{envelope['source_ref']['issue']}#note_[1-9][0-9]*", link))
    else:
        link = str(metadata.get('pr_url', ''))
        valid = metadata.get('completion') == 'complete' and re.fullmatch(root + r'merge_requests/[1-9][0-9]*', link)
    return link if valid else None
