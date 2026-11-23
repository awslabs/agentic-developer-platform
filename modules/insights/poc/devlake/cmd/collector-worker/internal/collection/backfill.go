package collection

import "context"

type NativeProvider interface {
	FetchPage(context.Context, Source, string, int) (NativePage, error)
}

type BoundedWindow struct {
	Records    Reconciled
	NextCursor string
	Complete   bool
}

func CollectBoundedWindow(ctx context.Context, job Job, source Source, generation int64,
	authority Authority, reader GenerationReader, provider NativeProvider, classifier Classifier,
	startCursor string, expected []NativeKey) (BoundedWindow, error) {
	if err := CheckFlags(); err != nil {
		return BoundedWindow{}, err
	}
	if len(job.Sources) != 1 || job.Sources[0] != source || !validEvidenceSources(job.Sources) ||
		job.PageSize < 1 || job.PageSize > 100 || job.PageLimit < 1 || job.PageLimit > 5 ||
		provider == nil || classifier == nil || expected == nil || len(startCursor) > 512 {
		return BoundedWindow{}, ErrIncomplete
	}
	cursor := startCursor
	visited := map[string]bool{cursor: true}
	pages := make([]NativePage, 0, job.PageLimit)
	for range job.PageLimit {
		page, err := FetchFencedPage(ctx, source, generation, authority, reader, func(ctx context.Context) (NativePage, error) {
			return provider.FetchPage(ctx, source, cursor, job.PageSize)
		})
		if err != nil {
			return BoundedWindow{}, err
		}
		if len(page.Records) == 0 && !page.Complete || len(page.NextCursor) > 512 ||
			!page.Complete && (page.NextCursor == "" || visited[page.NextCursor]) {
			return BoundedWindow{}, ErrIncomplete
		}
		pages = append(pages, page)
		if page.Complete {
			break
		}
		cursor = page.NextCursor
		visited[cursor] = true
	}
	complete := pages[len(pages)-1].Complete
	records, err := reconcile(ctx, source, source.ConnectionID, pages, expected, classifier, complete, 64*1024*1024)
	if err != nil {
		return BoundedWindow{}, err
	}
	if err := checkFence(ctx, source, generation, authority, reader); err != nil {
		return BoundedWindow{}, err
	}
	if complete {
		return BoundedWindow{Records: records, Complete: true}, nil
	}
	return BoundedWindow{Records: records, NextCursor: cursor}, nil
}

func CollectVerifiedPages(ctx context.Context, job Job, generation int64, authority Authority,
	reader GenerationReader, provider NativeProvider, classifier Classifier,
	expected map[Source][]NativeKey) ([]Reconciled, error) {
	if err := CheckFlags(); err != nil {
		return nil, err
	}
	if !validEvidenceSources(job.Sources) || job.PageSize < 1 || job.PageSize > 100 ||
		job.PageLimit < 1 || job.PageLimit > 5 || provider == nil || classifier == nil || len(expected) != len(job.Sources) {
		return nil, ErrIncomplete
	}
	results := make([]Reconciled, 0, len(job.Sources))
	for _, source := range job.Sources {
		if expected[source] == nil {
			return nil, ErrIncomplete
		}
		cursor := ""
		pages := make([]NativePage, 0, job.PageLimit)
		for range job.PageLimit {
			page, err := FetchFencedPage(ctx, source, generation, authority, reader, func(ctx context.Context) (NativePage, error) {
				return provider.FetchPage(ctx, source, cursor, job.PageSize)
			})
			if err != nil {
				return nil, err
			}
			pages = append(pages, page)
			if page.Complete {
				break
			}
			cursor = page.NextCursor
		}
		result, err := Reconcile(ctx, source, source.ConnectionID, pages, expected[source], classifier)
		if err != nil {
			return nil, err
		}
		results = append(results, result)
	}
	for _, source := range job.Sources {
		if err := checkFence(ctx, source, generation, authority, reader); err != nil {
			return nil, err
		}
	}
	return results, nil
}
