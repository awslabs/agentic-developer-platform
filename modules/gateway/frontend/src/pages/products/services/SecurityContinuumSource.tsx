interface Props {
  branch?: string;
  sourceCommit?: string;
  targetBranch?: string;
}

/** Run evidence only: never infer an old repair's target from Product defaults. */
export default function SecurityContinuumSource({ branch, sourceCommit, targetBranch }: Props) {
  if (!branch && !sourceCommit && !targetBranch) return null;
  return <section aria-label={targetBranch ? 'Scan source and repair target' : 'Scan source'}>
    <dl>
      {branch && <><dt>Source branch</dt><dd><code>{branch}</code></dd></>}
      {sourceCommit && <><dt>Scan source commit</dt><dd><code>{sourceCommit}</code></dd></>}
      {targetBranch && <><dt>PR target branch</dt><dd><code>{targetBranch}</code></dd></>}
    </dl>
    <p>The scan uses the recorded commit.{targetBranch && ' Repairs open their pull request against the saved target branch.'}</p>
  </section>;
}
