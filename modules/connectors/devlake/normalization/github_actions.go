package normalization

import (
	"context"
	"fmt"

	corecontext "github.com/apache/devlake/core/context"
	"github.com/apache/devlake/core/models"
	"github.com/apache/devlake/helpers/pluginhelper/api"
	implcontext "github.com/apache/devlake/impls/context"
	github "github.com/apache/devlake/plugins/github/tasks"
)

// GithubActions normalizes broker-staged run and attempt-job responses with the
// pinned native extractors and converters. The caller owns attempt ordering,
// authority, staging, snapshot sealing, and the transaction boundary.
func GithubActions(ctx context.Context, res corecontext.BasicRes, options github.GithubOptions, enrich *api.RegexEnricher, policy models.SyncPolicy) error {
	if err := ready(ctx, res, "github", enrich); err != nil {
		return err
	}
	if options.ConnectionId == 0 || options.GithubId < 1 || options.Name == "" {
		return fmt.Errorf("a GitHub connection and selected repository are required")
	}
	if !res.GetDal().HasTable("_raw_"+github.RAW_RUN_TABLE) || !res.GetDal().HasTable("_raw_"+github.RAW_JOB_TABLE) {
		return fmt.Errorf("GitHub raw run and job tables are not provisioned")
	}
	data := &github.GithubTaskData{Options: &options, RegexEnricher: enrich}
	runExtract := implcontext.NewStandaloneSubTaskContext(ctx, res, github.ExtractRunsMeta.Name, data, "github", &policy)
	if err := github.ExtractRuns(runExtract); err != nil {
		return err
	}
	runConvert := implcontext.NewStandaloneSubTaskContext(ctx, res, github.ConvertRunsMeta.Name, data, "github", &policy)
	if err := github.ConvertRuns(runConvert); err != nil {
		return err
	}
	jobExtract := implcontext.NewStandaloneSubTaskContext(ctx, res, github.ExtractJobsMeta.Name, data, "github", &policy)
	if err := github.ExtractJobs(jobExtract); err != nil {
		return err
	}
	jobConvert := implcontext.NewStandaloneSubTaskContext(ctx, res, github.ConvertJobsMeta.Name, data, "github", &policy)
	return github.ConvertJobs(jobConvert)
}
