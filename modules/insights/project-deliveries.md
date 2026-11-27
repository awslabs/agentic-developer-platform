# Project deliveries

Open a Product, choose a project, and select **Insights → Deliveries**. Choose
an issue to follow its agent work, pull or merge request, CI/tests, merge and
deployment. The view is shared by all projects with admitted source evidence.

An Insights URL ending in `?view=deliveries` opens this tab directly. The selected
view remains in the URL when switching tabs, so bookmarks and shared links open
the intended view.

Each event includes the available source link, commit, outcome and evidence
connections. Failed attempts remain visible after a successful retry. A missing
stage means evidence is unavailable; it does not establish failure. Agent use is
optional. Detailed identifiers and available report downloads are under
**Technical evidence and downloads**.

The view reads the existing authorized Insights dataset; navigation does not
start collection. Source verification checks current repository access before a
trace read. A trace depends on its actually linked repositories, including
connected records outside the current page, rather than unrelated repositories
in the same dataset. Publication and continuous provider collection must be
configured separately. An imported snapshot does not imply continuous ingestion.

**DORA metrics** uses the selected repository, environment and reporting window.
Use complete reporting days when source coverage does not extend through now.
Incident/restoration coverage is required for failure and recovery metrics;
missing coverage is shown as unavailable rather than zero.

Deploy this frontend through the normal Gateway source release. A manual demo
build whose source has not reached the release branch will be replaced by the
next ordinary frontend deployment.
